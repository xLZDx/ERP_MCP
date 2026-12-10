#Requires -Version 5.1
<#
.SYNOPSIS
  Keeps the remotely managed Cloudflare Tunnel ingress in step with the real lane ports.

.DESCRIPTION
  The lane ports (IdP, gateway) are recorded in the lane env.json. The Cloudflare tunnel ingress
  stores the same ports as origin URLs. When Windows reserves a port range (WinNAT/Hyper-V dynamic
  excluded ranges) the lane has to move to other ports, and a stale ingress then answers 502/503.
  This script reads the ports from env.json and rewrites only the origin port of the known hostnames,
  so a port move never needs a manual Cloudflare edit again.

  The API token is read from a DPAPI file (current user) outside git; it is never printed.
  Files (under %LOCALAPPDATA%\ERP_MCP\cloudflared\razer):
    cf-api.json         {"account_id": "...", "tunnel_id": "..."}  (not secret)
    cf-api-token.dpapi  DPAPI-protected API token (needs Cloudflare Tunnel: Edit on the account)

  Exit codes: 0 in sync or updated, 1 hard failure, 2 refused (local ports are not listening).
#>
[CmdletBinding()]
param(
    [string]$LaneEnv = 'D:\ERP_MCP_Testbed\real1c_e2e\env.json',
    [string]$CredDir = (Join-Path $env:LOCALAPPDATA 'ERP_MCP\cloudflared\razer'),
    [ValidateSet('razer-erp-mcp-idp.sptr.space')]
    [string]$IdpHost = 'razer-erp-mcp-idp.sptr.space',
    [ValidateSet('razer-erp-mcp.sptr.space')]
    [string]$GatewayHost = 'razer-erp-mcp.sptr.space',
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Security

function Write-Log([string]$m) { Write-Host ('[cf-ingress-sync] ' + $m) }

function Test-Listening([int]$Port) {
    return [bool](Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
}

try {
    $lane = Get-Content -LiteralPath $LaneEnv -Raw | ConvertFrom-Json
    $idpPort = [int]$lane.ports.idp
    $gwPort = [int]$lane.ports.gateway
    if ($idpPort -lt 1024 -or $gwPort -lt 1024 -or $idpPort -eq $gwPort) { throw 'lane ports are invalid' }

    $cred = Get-Content -LiteralPath (Join-Path $CredDir 'cf-api.json') -Raw | ConvertFrom-Json
    $protected = [IO.File]::ReadAllBytes((Join-Path $CredDir 'cf-api-token.dpapi'))
    $bytes = [Security.Cryptography.ProtectedData]::Unprotect($protected, $null, 'CurrentUser')
    $token = [Text.Encoding]::UTF8.GetString($bytes).Trim()
    [Array]::Clear($bytes, 0, $bytes.Length)
    $headers = @{ Authorization = "Bearer $token" }
    $uri = 'https://api.cloudflare.com/client/v4/accounts/{0}/cfd_tunnel/{1}/configurations' -f $cred.account_id, $cred.tunnel_id

    $wanted = @{ $IdpHost = $idpPort; $GatewayHost = $gwPort }
    $current = (Invoke-RestMethod -Uri $uri -Headers $headers -Method Get -TimeoutSec 20).result.config

    # Each hostname must have at least one rule (the real tunnel config holds several path rules per
    # hostname), and EVERY rule of that hostname must have a plain http://127.0.0.1:<port> origin;
    # anything else is refused instead of being reported as "in sync".
    foreach ($h in $wanted.Keys) {
        $matches_ = @($current.ingress | Where-Object { $_.hostname -eq $h })
        if ($matches_.Count -lt 1) {
            throw ('ingress rule for ' + $h + ' is missing')
        }
        foreach ($m in $matches_) {
            if ($m.service -notmatch '^http://127\.0\.0\.1:\d+$') {
                throw ('ingress rule for ' + $h + ' has an unsupported origin')
            }
        }
    }

    $changes = @()
    foreach ($rule in $current.ingress) {
        if ($rule.hostname -and $wanted.ContainsKey($rule.hostname) -and $rule.service -match '^http://127\.0\.0\.1:\d+$') {
            $target = 'http://127.0.0.1:' + $wanted[$rule.hostname]
            if ($rule.service -cne $target) {
                $changes += ('{0}{1}: {2} -> {3}' -f $rule.hostname, $rule.path, $rule.service, $target)
                $rule.service = $target
            }
        }
    }
    if ($changes.Count -eq 0) { Write-Log ('in sync (idp=' + $idpPort + ' gateway=' + $gwPort + ')'); exit 0 }

    $changes | ForEach-Object { Write-Log ('drift: ' + $_) }
    foreach ($p in $idpPort, $gwPort) {
        if (-not (Test-Listening $p)) {
            Write-Log ('refused: local port ' + $p + ' is not listening; start the lane first')
            exit 2
        }
    }
    if ($DryRun) { Write-Log 'dry run: not applied'; exit 0 }

    $body = @{ config = $current } | ConvertTo-Json -Depth 10
    $null = Invoke-RestMethod -Uri $uri -Headers $headers -Method Put -ContentType 'application/json' -Body $body -TimeoutSec 20
    $after = (Invoke-RestMethod -Uri $uri -Headers $headers -Method Get -TimeoutSec 20).result.config
    foreach ($h in $wanted.Keys) {
        $verified = @($after.ingress | Where-Object { $_.hostname -eq $h })
        $expected = 'http://127.0.0.1:' + $wanted[$h]
        if ($verified.Count -lt 1 -or @($verified | Where-Object { $_.service -cne $expected }).Count -gt 0) {
            throw ('ingress for ' + $h + ' still differs after update')
        }
    }
    Write-Log ('updated ingress: idp=' + $idpPort + ' gateway=' + $gwPort)
    exit 0
}
catch {
    Write-Log ('FAIL: ' + $_.Exception.Message)
    exit 1
}
