<#
.SYNOPSIS
  Idempotent starter for the ERP_MCP test stack on the 1C host: PostgreSQL, Redis, Apache (1C OData), lane proxies,
  OData sidecar, test IdP and the MCP gateway. Safe to run repeatedly: a component starts only when its port is closed.
  Intended to run from a scheduled task (so the processes outlive the SSH session). Actions: Start (default), Status.

  Secrets: the gateway env file and the 1C reader DPAPI blob stay under -Root\env (ACL: user + Administrators).
  The reader password is decrypted in-process and exists only in the gateway process environment.
#>
[CmdletBinding()]
param(
    [ValidateSet('Start', 'Status')][string]$Action = 'Start',
    [string]$Root = 'D:\1c\mcp',
    [string]$BindIp = '100.88.71.74'
)
$ErrorActionPreference = 'Continue'
Add-Type -AssemblyName System.Security

$Logs = Join-Path $Root 'logs'
$EnvDir = Join-Path $Root 'env'
$App = Join-Path $Root 'app\gateway'
$Py = Join-Path $Root 'venv\Scripts\python.exe'
$Node = Join-Path $Root 'runtime\node\node.exe'
$Sidecar = Join-Path $Root 'app\sidecar\real1c_sidecar_app'
$Httpd = 'D:\1c\env\apache24\bin\httpd.exe'
$LogFile = Join-Path $Logs 'stack.log'
New-Item -ItemType Directory -Force -Path $Logs | Out-Null

function Log([string]$m) { Add-Content -Path $LogFile -Value ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + '  ' + $m) -Encoding UTF8 }
function Test-Port([int]$p) { [bool](Get-NetTCPConnection -State Listen -LocalPort $p -ErrorAction SilentlyContinue) }
function Wait-Port([int]$p, [int]$s) { $e = (Get-Date).AddSeconds($s); while ((Get-Date) -lt $e) { if (Test-Port $p) { return $true }; Start-Sleep -Seconds 2 }; return $false }
function Test-Address([string]$a) { [bool](Get-NetIPAddress -AddressFamily IPv4 -IPAddress $a -ErrorAction SilentlyContinue) }
function Wait-Address([string]$a, [int]$s) { $e = (Get-Date).AddSeconds($s); while ((Get-Date) -lt $e) { if (Test-Address $a) { return $true }; Start-Sleep -Seconds 2 }; return (Test-Address $a) }
function Assert-RequiredGatewayReady([bool]$Ready) {
    if (-not $Ready) { throw 'GATEWAY_NOT_READY' }
    return $true
}
function Test-RequiredGatewayReady([string]$Uri) {
    try {
        $response = Invoke-RestMethod -Uri $Uri -Method Get -TimeoutSec 3 -ErrorAction Stop
        return ($response.status -ceq 'ready')
    } catch {
        return $false
    }
}
function Wait-RequiredGatewayReady([string]$Uri, [int]$Attempts = 12) {
    for ($attempt = 0; $attempt -lt $Attempts; $attempt++) {
        if (Test-RequiredGatewayReady -Uri $Uri) { return $true }
        if ($attempt + 1 -lt $Attempts) { Start-Sleep -Seconds 2 }
    }
    return $false
}
function Start-Hidden([string]$File, [string[]]$Args2, [string]$Dir, [string]$Name) {
    $p = @{ FilePath = $File; WorkingDirectory = $Dir; WindowStyle = 'Hidden'; PassThru = $true
            RedirectStandardOutput = (Join-Path $Logs ($Name + '.out.log')); RedirectStandardError = (Join-Path $Logs ($Name + '.err.log')) }
    if ($Args2) { $p.ArgumentList = $Args2 }
    Start-Process @p | Out-Null
}
function Get-TunnelProcessArguments($State, [string]$ExecutablePath) {
    if (-not $State -or -not $State.Process -or $State.Process.ExecutablePath -ine $ExecutablePath) { return $null }
    $commandLine = [string]$State.Process.CommandLine
    $quotedPrefix = '"' + $ExecutablePath + '" '
    $plainPrefix = $ExecutablePath + ' '
    if ($commandLine.StartsWith($quotedPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        return $commandLine.Substring($quotedPrefix.Length)
    }
    if ($commandLine.StartsWith($plainPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        return $commandLine.Substring($plainPrefix.Length)
    }
    return $null
}
function Test-TunnelProcess($State, [string]$ExecutablePath, [string]$ExpectedArguments) {
    $actualArguments = Get-TunnelProcessArguments -State $State -ExecutablePath $ExecutablePath
    return ($null -ne $actualArguments -and $actualArguments -ceq $ExpectedArguments)
}
function Test-TunnelClientHealth([string]$ClientPath, [uint32]$ProcessId) {
    try {
        $healthOutput = (& $ClientPath health --port 21090 --pid $ProcessId --require-control-plane-poll --json 2>&1 | Out-String).Trim()
        if ($LASTEXITCODE -ne 0) { return $false }
        $health = $healthOutput | ConvertFrom-Json -ErrorAction Stop
        return ($health.result -ceq 'ok' -and $health.healthz.ok -eq $true -and
            $health.readyz.ok -eq $true -and $health.control_plane_poll.ok -eq $true)
    } catch {
        return $false
    }
}
function Stop-ExactTunnelProcess($Snapshot, [string]$ExecutablePath, [string]$ExpectedArguments) {
    if (-not $Snapshot -or -not $Snapshot.Process -or
        -not (Test-TunnelProcess -State $Snapshot -ExecutablePath $ExecutablePath -ExpectedArguments $ExpectedArguments)) {
        return $false
    }
    $processHandle = $null
    try {
        $processHandle = [System.Diagnostics.Process]::GetProcessById([int]$Snapshot.Process.ProcessId)
        $handleStart = $processHandle.StartTime
        $handlePath = $processHandle.MainModule.FileName
        $expectedStart = [datetime]$Snapshot.Process.CreationDate
        if ($processHandle.HasExited -or $handlePath -ine $ExecutablePath -or
            [Math]::Abs(($handleStart - $expectedStart).TotalSeconds) -gt 1) {
            Log 'tunnel-client: retained process handle did not match the captured executable and start time; leaving it untouched'
            return $false
        }
        $current = Get-TunnelListenerState
        if (-not $current -or -not $current.Process -or
            $current.Process.ProcessId -ne $Snapshot.Process.ProcessId -or
            $current.Process.CreationDate -ne $Snapshot.Process.CreationDate -or
            -not (Test-TunnelProcess -State $current -ExecutablePath $ExecutablePath -ExpectedArguments $ExpectedArguments)) {
            Log 'tunnel-client: listener identity changed before stop; leaving the current owner untouched'
            return $false
        }
        $processHandle.Refresh()
        if ($processHandle.HasExited -or $processHandle.StartTime -ne $handleStart) {
            Log 'tunnel-client: retained process exited or changed before termination; leaving the current owner untouched'
            return $false
        }
        $processHandle.Kill()
        if (-not $processHandle.WaitForExit(15000)) {
            Log 'tunnel-client: verified managed process did not exit within the stop deadline'
            return $false
        }
    }
    catch {
        Log 'tunnel-client: verified managed process could not be stopped'
        return $false
    } finally {
        if ($processHandle) { $processHandle.Dispose() }
    }
    $deadline = (Get-Date).AddSeconds(15)
    while ((Test-Port 21090) -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 1 }
    return (-not (Test-Port 21090))
}
function Stop-TunnelProfileProcess([string]$ExecutablePath, [string]$ExpectedArguments) {
    $state = Get-TunnelListenerState
    if (-not $state) { return $true }
    if (-not (Test-TunnelProcess -State $state -ExecutablePath $ExecutablePath -ExpectedArguments $ExpectedArguments)) {
        Log 'tunnel-client: failed profile left a listener with an unverified identity; executable replacement refused'
        return $false
    }
    return (Stop-ExactTunnelProcess -Snapshot $state -ExecutablePath $ExecutablePath -ExpectedArguments $ExpectedArguments)
}
function Get-Sha256([string]$Path) {
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256 -ErrorAction Stop).Hash
}
function Get-TunnelUpgradeMarkerPath([string]$ExpectedPath, [string]$ExpectedHash) {
    return $ExpectedPath + '.pending-' + $ExpectedHash.Substring(0, 12) + '.json'
}
function Read-TunnelUpgradeMarker([string]$ExpectedPath, [string]$ExpectedHash) {
    $markerPath = Get-TunnelUpgradeMarkerPath -ExpectedPath $ExpectedPath -ExpectedHash $ExpectedHash
    if (-not (Test-Path -LiteralPath $markerPath)) { return @{ exists = $false; valid = $true; path = $markerPath } }
    try {
        $marker = Get-Content -LiteralPath $markerPath -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
        $expectedFullPath = [IO.Path]::GetFullPath($ExpectedPath)
        if ($marker.schema_version -ne 1 -or
            [IO.Path]::GetFullPath([string]$marker.expected_path) -ine $expectedFullPath -or
            [string]$marker.target_hash -cne $ExpectedHash) {
            return @{ exists = $true; valid = $false; path = $markerPath }
        }
        $priorExists = [bool]$marker.prior_exists
        $priorHash = [string]$marker.prior_hash
        $backupPath = [string]$marker.backup_path
        if ($priorExists) {
            $expectedBackupPath = $ExpectedPath + '.pre-v0.0.21.' + $priorHash.Substring(0, [Math]::Min(12, $priorHash.Length))
            if ($priorHash -notmatch '^[A-Fa-f0-9]{64}$' -or
                [IO.Path]::GetFullPath($backupPath) -ine [IO.Path]::GetFullPath($expectedBackupPath) -or
                -not (Test-Path -LiteralPath $backupPath) -or
                (Get-Sha256 $backupPath) -cne $priorHash) {
                return @{ exists = $true; valid = $false; path = $markerPath }
            }
        } elseif ($priorHash -or $backupPath) {
            return @{ exists = $true; valid = $false; path = $markerPath }
        }
        return @{ exists = $true; valid = $true; path = $markerPath; prior_exists = $priorExists;
            prior_hash = $priorHash; backup_path = $backupPath; target_hash = $ExpectedHash }
    } catch {
        return @{ exists = $true; valid = $false; path = $markerPath }
    }
}
function Write-TunnelUpgradeMarker([string]$ExpectedPath, [string]$ExpectedHash, $InstallState) {
    $markerPath = Get-TunnelUpgradeMarkerPath -ExpectedPath $ExpectedPath -ExpectedHash $ExpectedHash
    if (Test-Path -LiteralPath $markerPath) {
        $existing = Read-TunnelUpgradeMarker -ExpectedPath $ExpectedPath -ExpectedHash $ExpectedHash
        if ($existing.valid -and $existing.exists -and
            $existing.prior_exists -eq [bool]$InstallState.prior_exists -and
            $existing.prior_hash -ceq [string]$InstallState.prior_hash -and
            $existing.backup_path -ceq [string]$InstallState.backup_path) {
            return $markerPath
        }
        throw 'TUNNEL_UPGRADE_MARKER_CONFLICT'
    }
    $temporaryPath = $markerPath + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
    try {
        $document = [ordered]@{
            schema_version = 1
            expected_path = [IO.Path]::GetFullPath($ExpectedPath)
            target_hash = $ExpectedHash
            prior_exists = [bool]$InstallState.prior_exists
            prior_hash = [string]$InstallState.prior_hash
            backup_path = [string]$InstallState.backup_path
        }
        [IO.File]::WriteAllText($temporaryPath, ($document | ConvertTo-Json -Compress), [Text.UTF8Encoding]::new($false))
        Move-Item -LiteralPath $temporaryPath -Destination $markerPath -ErrorAction Stop
        return $markerPath
    } finally {
        if (Test-Path -LiteralPath $temporaryPath) { Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction SilentlyContinue }
    }
}
function Clear-TunnelUpgradeMarker([string]$ExpectedPath, [string]$ExpectedHash) {
    $marker = Read-TunnelUpgradeMarker -ExpectedPath $ExpectedPath -ExpectedHash $ExpectedHash
    if (-not $marker.exists) { return $true }
    if (-not $marker.valid) {
        Log 'tunnel-client: upgrade marker did not validate; it is retained'
        return $false
    }
    try {
        Remove-Item -LiteralPath $marker.path -Force -ErrorAction Stop
        return (-not (Test-Path -LiteralPath $marker.path))
    } catch {
        Log 'tunnel-client: verified upgrade marker could not be removed; it is retained'
        return $false
    }
}
function Install-StagedTunnelClient([string]$ExpectedPath, [string]$StagedPath, [string]$ExpectedHash) {
    $result = [ordered]@{ ok = $true; changed = $false; rollback_available = $false; pending_marker_path = $null; prior_exists = (Test-Path -LiteralPath $ExpectedPath); prior_hash = $null; backup_path = $null; installed_hash = $null }
    if (-not (Test-Path -LiteralPath $StagedPath)) { return $result }
    try {
        if ((Get-Sha256 $StagedPath) -cne $ExpectedHash) {
            Log 'tunnel-client: staged upgrade rejected because SHA256 did not match the pinned release'
            $result.ok = $false
            return $result
        }
        if ($result.prior_exists) {
            $result.prior_hash = Get-Sha256 $ExpectedPath
            if ($result.prior_hash -ceq $ExpectedHash) {
                $result.installed_hash = $ExpectedHash
                $pending = Read-TunnelUpgradeMarker -ExpectedPath $ExpectedPath -ExpectedHash $ExpectedHash
                if (-not $pending.valid) {
                    Log 'tunnel-client: pending upgrade marker is invalid; automatic recovery refused'
                    $result.ok = $false
                    return $result
                }
                if ($pending.exists) {
                    $result.pending_marker_path = $pending.path
                    $result.prior_exists = $pending.prior_exists
                    $result.prior_hash = $pending.prior_hash
                    $result.backup_path = $pending.backup_path
                    $result.rollback_available = [bool]$pending.prior_exists
                    Log 'tunnel-client: found an interrupted upgrade marker; verified previous binary is available for recovery'
                }
                return $result
            }
            $result.backup_path = $ExpectedPath + '.pre-v0.0.21.' + $result.prior_hash.Substring(0, 12)
            if (Test-Path -LiteralPath $result.backup_path) {
                if ((Get-Sha256 $result.backup_path) -cne $result.prior_hash) {
                    Log 'tunnel-client: existing rollback copy did not match the active binary; upgrade refused'
                    $result.ok = $false
                    return $result
                }
            } else {
                Copy-Item -LiteralPath $ExpectedPath -Destination $result.backup_path -ErrorAction Stop
                if ((Get-Sha256 $result.backup_path) -cne $result.prior_hash) {
                    Remove-Item -LiteralPath $result.backup_path -Force -ErrorAction SilentlyContinue
                    Log 'tunnel-client: rollback copy verification failed; upgrade refused'
                    $result.ok = $false
                    return $result
                }
            }
        }
        $result.pending_marker_path = Write-TunnelUpgradeMarker -ExpectedPath $ExpectedPath -ExpectedHash $ExpectedHash -InstallState $result
        $result.rollback_available = [bool]$result.prior_exists
        $temporaryPath = $ExpectedPath + '.next-' + [guid]::NewGuid().ToString('N') + '.tmp'
        $replaceBackupPath = $null
        try {
            Copy-Item -LiteralPath $StagedPath -Destination $temporaryPath -ErrorAction Stop
            if ((Get-Sha256 $temporaryPath) -cne $ExpectedHash) {
                Log 'tunnel-client: temporary staged copy failed SHA256 verification'
                $result.ok = $false
                return $result
            }
            if ($result.prior_exists) {
                $replaceBackupPath = $ExpectedPath + '.replace-' + [guid]::NewGuid().ToString('N') + '.bak'
                [System.IO.File]::Replace($temporaryPath, $ExpectedPath, $replaceBackupPath)
                $result.changed = $true
                $result.installed_hash = $ExpectedHash
                if ((Get-Sha256 $replaceBackupPath) -cne $result.prior_hash) {
                    throw 'TUNNEL_REPLACE_BACKUP_HASH_MISMATCH'
                }
            } else {
                Move-Item -LiteralPath $temporaryPath -Destination $ExpectedPath -ErrorAction Stop
                $result.changed = $true
                $result.installed_hash = $ExpectedHash
            }
            if ((Get-Sha256 $ExpectedPath) -cne $ExpectedHash) {
                Log 'tunnel-client: atomic replacement did not retain the pinned SHA256'
                if (Restore-TunnelClient -ExpectedPath $ExpectedPath -InstallState $result) {
                    $result.changed = $false
                }
                $result.ok = $false
                return $result
            }
            Log ('tunnel-client: installed verified v0.0.21 binary; sha256=' + $ExpectedHash)
            return $result
        } finally {
            if (Test-Path -LiteralPath $temporaryPath) { Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction SilentlyContinue }
            if ($replaceBackupPath -and (Test-Path -LiteralPath $replaceBackupPath)) {
                try {
                    if ((Get-Sha256 $replaceBackupPath) -ceq $result.prior_hash) {
                        Remove-Item -LiteralPath $replaceBackupPath -Force -ErrorAction Stop
                    }
                } catch {
                    Log 'tunnel-client: verified atomic-replace backup could not be removed; it is retained'
                }
            }
        }
    } catch {
        $failureType = $_.Exception.GetType().Name
        $failureCode = '0x' + $_.Exception.HResult.ToString('X8')
        Log ('tunnel-client: staged replacement failed; error_type=' + $failureType + ' hresult=' + $failureCode)
        if (-not $result.changed -and (Test-Path -LiteralPath $ExpectedPath)) {
            try { $result.changed = ((Get-Sha256 $ExpectedPath) -ceq $ExpectedHash) } catch { }
            if ($result.changed) { $result.installed_hash = $ExpectedHash }
        }
        if ($result.changed -and (Restore-TunnelClient -ExpectedPath $ExpectedPath -InstallState $result)) {
            $result.changed = $false
        }
        $result.ok = $false
        return $result
    }
}
function Restore-TunnelClient([string]$ExpectedPath, $InstallState) {
    if (-not $InstallState.changed -and -not $InstallState.rollback_available -and -not $InstallState.pending_marker_path) { return $true }
    $temporaryPath = $ExpectedPath + '.restore-' + [guid]::NewGuid().ToString('N') + '.tmp'
    $restoreBackupPath = $ExpectedPath + '.restore-current-' + [guid]::NewGuid().ToString('N') + '.bak'
    try {
        if (-not $InstallState.prior_exists) {
            if (-not (Test-Path -LiteralPath $ExpectedPath) -or
                (Get-Sha256 $ExpectedPath) -cne $InstallState.installed_hash) {
                Log 'tunnel-client: new binary changed after installation; rollback refused'
                return $false
            }
            Remove-Item -LiteralPath $ExpectedPath -Force -ErrorAction Stop
            Log 'tunnel-client: removed the verified newly-created binary during rollback'
            if (Test-Path -LiteralPath $ExpectedPath) { return $false }
            [void](Clear-TunnelUpgradeMarker -ExpectedPath $ExpectedPath -ExpectedHash $InstallState.installed_hash)
            return $true
        }
        if (-not $InstallState.backup_path -or
            -not (Test-Path -LiteralPath $InstallState.backup_path) -or
            (Get-Sha256 $InstallState.backup_path) -cne $InstallState.prior_hash) {
            Log 'tunnel-client: verified previous binary is unavailable; automatic rollback refused'
            return $false
        }
        if (-not (Test-Path -LiteralPath $ExpectedPath) -or
            (Get-Sha256 $ExpectedPath) -cne $InstallState.installed_hash) {
            Log 'tunnel-client: active binary changed after installation; rollback refused'
            return $false
        }
        Copy-Item -LiteralPath $InstallState.backup_path -Destination $temporaryPath -ErrorAction Stop
        if ((Get-Sha256 $temporaryPath) -cne $InstallState.prior_hash) { return $false }
        if (Test-Path -LiteralPath $ExpectedPath) {
            [System.IO.File]::Replace($temporaryPath, $ExpectedPath, $restoreBackupPath)
        } else {
            Move-Item -LiteralPath $temporaryPath -Destination $ExpectedPath -ErrorAction Stop
        }
        if ((Get-Sha256 $ExpectedPath) -cne $InstallState.prior_hash) { return $false }
        if ((Test-Path -LiteralPath $restoreBackupPath) -and
            (Get-Sha256 $restoreBackupPath) -cne $InstallState.installed_hash) {
            Log 'tunnel-client: rollback preserved an unexpected active-file snapshot'
            return $false
        }
        if (Test-Path -LiteralPath $restoreBackupPath) {
            Remove-Item -LiteralPath $restoreBackupPath -Force -ErrorAction Stop
        }
        [void](Clear-TunnelUpgradeMarker -ExpectedPath $ExpectedPath -ExpectedHash $InstallState.installed_hash)
        Log 'tunnel-client: restored and verified the previous binary'
        return $true
    } catch {
        $failureType = $_.Exception.GetType().Name
        $failureCode = '0x' + $_.Exception.HResult.ToString('X8')
        Log ('tunnel-client: previous binary rollback failed; error_type=' + $failureType + ' hresult=' + $failureCode)
        return $false
    } finally {
        if (Test-Path -LiteralPath $temporaryPath) { Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction SilentlyContinue }
        if (Test-Path -LiteralPath $restoreBackupPath) {
            try {
                if ((Get-Sha256 $restoreBackupPath) -ceq $InstallState.installed_hash) {
                    Remove-Item -LiteralPath $restoreBackupPath -Force -ErrorAction Stop
                }
            } catch {
                Log 'tunnel-client: verified rollback snapshot could not be removed; it is retained'
            }
        }
    }
}

$ports = [ordered]@{ postgres = 18432; redis = 19379; apache = 8088; proxy8191 = 8191; proxy8192 = 8192; proxy8193 = 8193; sidecar = 21768; idp = 21080; gateway = 21000; tunnel = 21090 }
if ($Action -eq 'Status') { foreach ($k in $ports.Keys) { $k + '=' + (Test-Port $ports[$k]) }; return }

$mutex = New-Object System.Threading.Mutex($false, 'Global\ERP_MCP_Ivan_Stack')
if (-not $mutex.WaitOne(0)) { Log 'another run is active, exiting'; return }
try {
    Log '=== stack pass ==='
    # 1. PostgreSQL + Redis (portable, detached through WMI by the helper)
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Root 'setup-mcp-data.ps1') -Action Start *>> $LogFile

    # 2. Apache with the 1C OData publication
    if (-not (Test-Port 8088)) {
        Start-Hidden $Httpd @('-d', 'D:/1c/env/apache24', '-f', 'D:/1c/env/apache24/conf/httpd-erp-mcp-remote.conf') 'D:\1c\env\apache24' 'apache'
        Log ('apache: ' + (Wait-Port 8088 30))
    }

    # 3. Lane proxies (read-only GET/HEAD) in front of the OData publication
    foreach ($port in 8191, 8192, 8193) {
        if (-not (Test-Port $port)) {
            $env:PYTHONPATH = (Join-Path $App 'src') + ';' + $App
            $env:LANE_PROXY_PORT = [string]$port
            $env:LANE_PROXY_MODE = 'head_compat'
            Start-Hidden $Py @((Join-Path $App 'scripts\real1c\lane_proxy.py')) $App ('lane_proxy_' + $port)
            Log ('proxy ' + $port + ': ' + (Wait-Port $port 30))
        }
    }
    Remove-Item Env:\LANE_PROXY_PORT, Env:\LANE_PROXY_MODE, Env:\PYTHONPATH -ErrorAction SilentlyContinue

    # load the gateway env (sets $env:* for this process only)
    . (Join-Path $EnvDir 'gateway.env.ps1')

    # 4. OData sidecar (loopback only)
    if (-not (Test-Port 21768)) {
        $env:SIDECAR_TOKEN = $env:BAG_ODATA_SIDECAR_TOKEN
        $env:ONEC_ALLOWED_HOSTS = '127.0.0.1:8191,127.0.0.1:8192,127.0.0.1:8193'
        $env:ONEC_EGRESS_CIDRS = '127.0.0.1/32'
        $env:PORT = '21768'
        Start-Hidden $Node @('lane_start.mjs') $Sidecar 'sidecar'
        Remove-Item Env:\SIDECAR_TOKEN, Env:\ONEC_ALLOWED_HOSTS, Env:\ONEC_EGRESS_CIDRS, Env:\PORT -ErrorAction SilentlyContinue
        Log ('sidecar: ' + (Wait-Port 21768 30))
    }

    # 5. Test IdP (loopback; the gateway reads its JWKS locally)
    if (-not (Test-Port 21080)) {
        $env:E2E_IDP_CONFIG = Join-Path $EnvDir 'idp-config.json'
        $env:PYTHONPATH = (Join-Path $App 'src') + ';' + $App
        Start-Hidden $Py @('-m', 'testbed.idp') $App 'idp'
        Log ('idp: ' + (Wait-Port 21080 30))
        Remove-Item Env:\E2E_IDP_CONFIG -ErrorAction SilentlyContinue
    }

    # 6. Gateway (needs the reader pair in its environment before it starts)
    if (-not (Wait-Address $BindIp 300)) {
        Log ("gateway: bind address " + $BindIp + " unavailable after 300 seconds; skipped")
        Assert-RequiredGatewayReady -Ready $false
    } elseif (Test-Port 21000) {
        $gatewayReady = Wait-RequiredGatewayReady -Uri ("http://{0}:21000/readyz" -f $BindIp)
        Log ('gateway readyz: ' + $gatewayReady)
        Assert-RequiredGatewayReady -Ready $gatewayReady
    } else {
        $blob = [IO.File]::ReadAllBytes((Join-Path $EnvDir 'test_reader_password.dpapi'))
        $plain = [Security.Cryptography.ProtectedData]::Unprotect($blob, $null, 'CurrentUser')
        $env:ERP_MCP_818HA_USER = 'ERP_MCP_TEST_READER'
        $env:ERP_MCP_818HA_PASSWORD = [Text.UTF8Encoding]::new($false).GetString($plain)
        [Array]::Clear($plain, 0, $plain.Length)
        $env:BAG_MACHINE_RECONCILED_SOURCES = 'onec-818ha-reference'
        $env:PYTHONPATH = (Join-Path $App 'src') + ';' + $App
        Start-Hidden $Py @('-m', 'uvicorn', 'business_ai_gateway.app:app', '--host', $BindIp, '--port', '21000', '--no-access-log') $App 'gateway'
        Remove-Item Env:\ERP_MCP_818HA_USER, Env:\ERP_MCP_818HA_PASSWORD -ErrorAction SilentlyContinue
        $gatewayReady = Wait-Port 21000 60
        if ($gatewayReady) {
            $gatewayReady = Wait-RequiredGatewayReady -Uri ("http://{0}:21000/readyz" -f $BindIp)
        }
        Log ('gateway: ' + $gatewayReady)
        Assert-RequiredGatewayReady -Ready $gatewayReady
    }
    # 7. Reconcile only the tunnel process whose executable and complete argument list
    # match run-tunnel.ps1. A port listener alone does not prove tunnel identity.
    $TunnelConfig = Join-Path $EnvDir 'tunnel.json'
    $TunnelKey = Join-Path $EnvDir 'tunnel_api_key.dpapi'
    $tunnelConfigExists = Test-Path -LiteralPath $TunnelConfig
    $tunnelKeyExists = Test-Path -LiteralPath $TunnelKey
    $tunnelReady = $false
    $tunnelProfile = 'NOT_CONFIGURED'
    if ($tunnelConfigExists -xor $tunnelKeyExists) {
        $tunnelProfile = 'PARTIAL_CONFIG'
        Log 'tunnel-client: configuration is incomplete; expected both tunnel.json and tunnel_api_key.dpapi'
    } elseif ($tunnelConfigExists -and $tunnelKeyExists) {
        $tunnelProfile = 'CONFIGURED_NOT_READY'
        try {
            $TunnelDocument = Get-Content $TunnelConfig -Raw | ConvertFrom-Json -ErrorAction Stop
            $ConfiguredTunnelId = [string]$TunnelDocument.tunnel_id
            if ($ConfiguredTunnelId -notmatch '^tunnel_[A-Za-z0-9_-]+$') {
                $tunnelProfile = 'INVALID_CONFIG'
                Log 'tunnel-client: invalid or missing configured tunnel id; startup skipped'
            } else {
                $ExpectedTunnelClient = [IO.Path]::GetFullPath((Join-Path $Root 'tunnel\tunnel-client.exe'))
                $TunnelRunScript = [IO.Path]::GetFullPath((Join-Path $Root 'run-tunnel.ps1'))
                # These values mirror the default Cloudflare profile in run-tunnel.ps1.
                $ExpectedTunnelArguments = @(
                    'run', '--control-plane.tunnel-id', $ConfiguredTunnelId,
                    '--control-plane.api-key', 'env:CONTROL_PLANE_API_KEY',
                    '--mcp.server-url', 'http://100.88.71.74:21000/mcp',
                    '--mcp.oauth-trusted-origin', 'https://ivan-erp-mcp.sptr.space',
                    '--mcp.oauth-trusted-origin', 'https://ivan-erp-mcp-idp.sptr.space',
                    '--harpoon.oauth-forward-origin', 'https://ivan-erp-mcp.sptr.space',
                    '--harpoon.oauth-forward-origin', 'https://ivan-erp-mcp-idp.sptr.space',
                    '--harpoon.allow-plaintext-http',
                    '--health.listen-addr', '127.0.0.1:21090'
                ) -join ' '
                $ExpectedTunnelCommandLine = '"' + $ExpectedTunnelClient + '" ' + $ExpectedTunnelArguments

                function Get-TunnelListenerState {
                    $currentListener = Get-NetTCPConnection -State Listen -LocalPort 21090 -ErrorAction SilentlyContinue | Select-Object -First 1
                    if (-not $currentListener) { return $null }
                    $currentProcess = Get-CimInstance Win32_Process -Filter ("ProcessId=" + [uint32]$currentListener.OwningProcess) -ErrorAction SilentlyContinue
                    if (-not $currentProcess) { return @{ Listener = $currentListener; Process = $null } }
                    return @{ Listener = $currentListener; Process = $currentProcess }
                }

                function Test-ExpectedTunnelProcess($State) {
                    return (Test-TunnelProcess -State $State -ExecutablePath $ExpectedTunnelClient -ExpectedArguments $ExpectedTunnelArguments)
                }

                $LegacyTunnelArguments = @(
                    'run', '--control-plane.tunnel-id', $ConfiguredTunnelId,
                    '--control-plane.api-key', 'env:CONTROL_PLANE_API_KEY',
                    '--mcp.server-url', 'http://100.88.71.74:21000/mcp',
                    '--mcp.oauth-trusted-origin', 'https://ivan.tail08f9f9.ts.net',
                    '--harpoon.allow-plaintext-http',
                    '--health.listen-addr', '127.0.0.1:21090'
                ) -join ' '
                function Test-LegacyTunnelProcess($State) {
                    return (Test-TunnelProcess -State $State -ExecutablePath $ExpectedTunnelClient -ExpectedArguments $LegacyTunnelArguments)
                }

                function Start-TunnelProfile([string]$Profile, [string]$Arguments) {
                    $runArguments = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $TunnelRunScript,
                        '-Action', 'Run', '-Profile', $Profile)
                    try { Start-Hidden 'powershell.exe' $runArguments $Root 'tunnel' | Out-Null }
                    catch {
                        $failureType = $_.Exception.GetType().Name
                        $failureCode = '0x' + $_.Exception.HResult.ToString('X8')
                        Log ('tunnel-client: profile process could not be started; profile=' + $Profile + ' error_type=' + $failureType + ' hresult=' + $failureCode)
                        return $false
                    }
                    $startDeadline = (Get-Date).AddSeconds(30)
                    while ((Get-Date) -lt $startDeadline) {
                        $newState = Get-TunnelListenerState
                        if ($newState) {
                            if (-not (Test-TunnelProcess -State $newState -ExecutablePath $ExpectedTunnelClient -ExpectedArguments $Arguments)) {
                                Log 'tunnel-client: port 21090 opened by a process that does not match the selected profile; leaving it untouched'
                                return $false
                            }
                            if (Test-TunnelClientHealth -ClientPath $ExpectedTunnelClient -ProcessId ([uint32]$newState.Process.ProcessId)) {
                                Log ('tunnel-client: control-plane poll verified for profile ' + $Profile)
                                return $true
                            }
                        }
                        Start-Sleep -Seconds 1
                    }
                    Log ('tunnel-client: profile did not reach authenticated control-plane health: ' + $Profile)
                    return $false
                }

                function Start-ConfiguredTunnelClient {
                    $StagedTunnelClient = Join-Path $Root 'tunnel\tunnel-client-v0.0.21.exe'
                    $StagedTunnelClientHash = 'E0B2F25D08F24A4DDB7A04F3D43B62F88D4B18A5B20F2E478295CD8F353F21E5'
                    $installState = Install-StagedTunnelClient -ExpectedPath $ExpectedTunnelClient `
                        -StagedPath $StagedTunnelClient -ExpectedHash $StagedTunnelClientHash
                    $primaryReady = $false
                    if ($installState.ok) {
                        $primaryReady = Start-TunnelProfile -Profile 'Cloudflare' -Arguments $ExpectedTunnelArguments
                    } else {
                        Log 'tunnel-client: continuing to the fallback profile after staged upgrade refusal'
                    }
                    if ($primaryReady) {
                        [void](Clear-TunnelUpgradeMarker -ExpectedPath $ExpectedTunnelClient -ExpectedHash $StagedTunnelClientHash)
                        return @{ ready = $true; profile = 'Cloudflare' }
                    }

                    $failedState = Get-TunnelListenerState
                    if ($failedState) {
                        if (-not (Test-TunnelProcess -State $failedState -ExecutablePath $ExpectedTunnelClient -ExpectedArguments $ExpectedTunnelArguments)) {
                            Log 'tunnel-client: failed primary left a listener with an unverified identity; rollback and fallback refused'
                            return @{ ready = $false; profile = 'UNVERIFIED_LISTENER' }
                        }
                        if (-not (Stop-ExactTunnelProcess -Snapshot $failedState -ExecutablePath $ExpectedTunnelClient -ExpectedArguments $ExpectedTunnelArguments)) {
                            return @{ ready = $false; profile = 'STOP_FAILED' }
                        }
                    }
                    $fallbackReady = Start-TunnelProfile -Profile 'TailscaleFallback' -Arguments $LegacyTunnelArguments
                    if ($fallbackReady) {
                        Log 'tunnel-client: Cloudflare primary is degraded; verified Tailscale fallback is active'
                        return @{ ready = $true; profile = 'TailscaleFallback' }
                    }
                    if (-not (Stop-TunnelProfileProcess -ExecutablePath $ExpectedTunnelClient -ExpectedArguments $LegacyTunnelArguments)) {
                        return @{ ready = $false; profile = 'FALLBACK_LISTENER_CLEANUP_FAILED' }
                    }
                    $rollbackCanRecover = ($installState.rollback_available -or -not $installState.prior_exists)
                    $upgradeNeedsRecovery = ($installState.changed -or $installState.pending_marker_path)
                    if ($upgradeNeedsRecovery -and $rollbackCanRecover) {
                        if (-not (Restore-TunnelClient -ExpectedPath $ExpectedTunnelClient -InstallState $installState)) {
                            return @{ ready = $false; profile = 'ROLLBACK_FAILED' }
                        }
                        if ($installState.prior_exists) {
                            $fallbackAfterRollback = Start-TunnelProfile -Profile 'TailscaleFallback' -Arguments $LegacyTunnelArguments
                            if ($fallbackAfterRollback) {
                                Log 'tunnel-client: restored the previous binary and verified Tailscale fallback after the pinned binary failed both profiles'
                                return @{ ready = $true; profile = 'TailscaleFallback' }
                            }
                            [void](Stop-TunnelProfileProcess -ExecutablePath $ExpectedTunnelClient -ExpectedArguments $LegacyTunnelArguments)
                        }
                    }
                    return @{ ready = $false; profile = 'DOWN' }
                }

                $tunnelReady = $false
                $tunnelProfile = 'DOWN'
                $state = $null
                $inspectDeadline = (Get-Date).AddSeconds(5)
                while ((Get-Date) -lt $inspectDeadline) {
                    $state = Get-TunnelListenerState
                    if ($state -or -not (Test-Port 21090)) { break }
                    Start-Sleep -Seconds 1
                }

                if (-not $state) {
                    $tunnelOutcome = Start-ConfiguredTunnelClient
                    $tunnelReady = $tunnelOutcome.ready
                    $tunnelProfile = $tunnelOutcome.profile
                } elseif (-not (Test-ExpectedTunnelProcess $state)) {
                    if (Test-LegacyTunnelProcess $state) {
                        $legacyReady = Test-TunnelClientHealth -ClientPath $ExpectedTunnelClient -ProcessId ([uint32]$state.Process.ProcessId)
                        if (-not (Test-Path -LiteralPath (Join-Path $Root 'tunnel\tunnel-client-v0.0.21.exe'))) {
                            $tunnelReady = $legacyReady
                            $tunnelProfile = if ($legacyReady) { 'TailscaleFallback' } else { 'LEGACY_UNHEALTHY' }
                            Log 'tunnel-client: verified legacy Tailscale profile retained because the pinned upgrade binary is absent'
                        } elseif (Stop-ExactTunnelProcess -Snapshot $state -ExecutablePath $ExpectedTunnelClient -ExpectedArguments $LegacyTunnelArguments) {
                            Log 'tunnel-client: stopped only the process matching the recorded legacy profile before upgrade'
                            $tunnelOutcome = Start-ConfiguredTunnelClient
                            $tunnelReady = $tunnelOutcome.ready
                            $tunnelProfile = $tunnelOutcome.profile
                        } else {
                            $tunnelProfile = 'LEGACY_STOP_FAILED'
                            Log 'tunnel-client: verified legacy process could not be stopped; no replacement attempted'
                        }
                    } else {
                        $ownerPid = if ($state.Process) { $state.Process.ProcessId } else { $state.Listener.OwningProcess }
                        Log ('tunnel-client: port 21090 is owned by an unmanaged or unverified process; leaving it untouched; pid=' + $ownerPid)
                        $tunnelProfile = 'UNMANAGED'
                    }
                } else {
                    $keyUpdatedAfterStart = ([datetime]$state.Process.CreationDate) -lt (Get-Item $TunnelKey).LastWriteTime
                    $existingHealth = Test-TunnelClientHealth -ClientPath $ExpectedTunnelClient -ProcessId ([uint32]$state.Process.ProcessId)
                    if (-not $keyUpdatedAfterStart -and $existingHealth) {
                        $tunnelReady = $true
                        $tunnelProfile = 'Cloudflare'
                        Log ('tunnel-client: configured process and control-plane poll verified for id ' + $ConfiguredTunnelId)
                    } else {
                        $currentState = Get-TunnelListenerState
                        if ($currentState -and $currentState.Listener.OwningProcess -eq $state.Process.ProcessId -and
                            (Test-ExpectedTunnelProcess $currentState) -and
                            $currentState.Process.CreationDate -eq $state.Process.CreationDate) {
                            Log ('tunnel-client: replacing managed process because its key predates the current key file; pid=' + $currentState.Process.ProcessId)
                            if (-not (Stop-ExactTunnelProcess -Snapshot $currentState -ExecutablePath $ExpectedTunnelClient -ExpectedArguments $ExpectedTunnelArguments)) {
                                Log 'tunnel-client: managed process stop was not confirmed; replacement skipped'
                            } else {
                                $tunnelOutcome = Start-ConfiguredTunnelClient
                                $tunnelReady = $tunnelOutcome.ready
                                $tunnelProfile = $tunnelOutcome.profile
                            }
                        } else {
                            Log 'tunnel-client: listener changed before replacement; leaving current owner untouched'
                            $tunnelProfile = 'LISTENER_CHANGED'
                        }
                    }
                }
            }
        } catch {
            Log ('tunnel-client: reconciliation failed: ' + $_.Exception.Message)
        }
    } else {
        Log 'tunnel-client: optional tunnel is not configured; startup skipped'
    }
    $summary = (($ports.Keys | ForEach-Object { $_ + '=' + (Test-Port $ports[$_]) }) -join ' ')
    Log ('summary: ' + $summary + ' tunnel_profile=' + $tunnelProfile + ' tunnel_control_plane_ready=' + [bool]$tunnelReady)
    if (($tunnelConfigExists -xor $tunnelKeyExists) -or
        (($tunnelConfigExists -and $tunnelKeyExists) -and -not $tunnelReady)) {
        throw 'TUNNEL_CLIENT_NOT_READY'
    }
}
finally { $mutex.ReleaseMutex(); $mutex.Dispose() }
