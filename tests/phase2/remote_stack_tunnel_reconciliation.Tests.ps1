$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$stackPath = Join-Path $repoRoot 'scripts\remote\run-mcp-stack.ps1'
$runnerPath = Join-Path $repoRoot 'scripts\remote\run-tunnel.ps1'
$stackTokens = $null
$stackErrors = $null
$runnerTokens = $null
$runnerErrors = $null
$stackAst = [System.Management.Automation.Language.Parser]::ParseFile(
    $stackPath, [ref]$stackTokens, [ref]$stackErrors
)
$runnerAst = [System.Management.Automation.Language.Parser]::ParseFile(
    $runnerPath, [ref]$runnerTokens, [ref]$runnerErrors
)
$stackText = Get-Content -LiteralPath $stackPath -Raw
$runnerText = Get-Content -LiteralPath $runnerPath -Raw

function Get-FunctionText($Ast, [string]$Name) {
    $definition = $Ast.Find({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
            $node.Name -eq $Name
    }, $true)
    if (-not $definition) { throw ('Function not found: ' + $Name) }
    return $definition.Extent.Text
}

function Get-ProfileArgumentBuilderText {
    $commonAssignment = $runnerAst.Find({
        param($node)
        $node -is [System.Management.Automation.Language.AssignmentStatementAst] -and
            $node.Left.Extent.Text -eq '$common' -and
            $node.Right.Extent.Text.StartsWith('@(')
    }, $true)
    $profileBranch = $runnerAst.Find({
        param($node)
        $node -is [System.Management.Automation.Language.IfStatementAst] -and
            $node.Clauses[0].Item1.Extent.Text -eq '$Profile -eq ''Cloudflare'''
    }, $true)
    $tailAssignment = $runnerAst.Find({
        param($node)
        $node -is [System.Management.Automation.Language.AssignmentStatementAst] -and
            $node.Left.Extent.Text -eq '$common' -and
            $node.Extent.Text -match "'--harpoon.allow-plaintext-http'"
    }, $true)
    if (-not $commonAssignment -or -not $profileBranch -or -not $tailAssignment) {
        throw 'Could not locate the complete profile argument builder'
    }
    $endOffset = $tailAssignment.Extent.EndOffset
    return $runnerText.Substring($commonAssignment.Extent.StartOffset, $endOffset - $commonAssignment.Extent.StartOffset) + "`n`$common"
}

Describe 'Remote tunnel profile and rollback contracts' {
    It 'constructs the Cloudflare client arguments with both trusted and forwarded origins' {
        ($runnerErrors.Count -eq 0) | Should Be $true
        $profileParam = $runnerAst.ParamBlock.Parameters | Where-Object {
            $_.Name.VariablePath.UserPath -eq 'Profile'
        } | Select-Object -First 1
        ($null -ne $profileParam) | Should Be $true
        $profileParam.Extent.Text | Should Match "ValidateSet\('Cloudflare', 'TailscaleFallback'\)"

        $cfg = [pscustomobject]@{ tunnel_id = 'tunnel_fixture_01' }
        $McpUrl = 'http://100.88.71.74:21000/mcp'
        $McpOrigin = 'https://ivan-erp-mcp.sptr.space'
        $IssuerOrigin = 'https://ivan-erp-mcp-idp.sptr.space'
        $HealthAddr = '127.0.0.1:21090'
        Set-Variable -Name Profile -Scope Local -Value 'Cloudflare'
        $actual = & ([scriptblock]::Create((Get-ProfileArgumentBuilderText)))
        $expected = @(
            '--control-plane.tunnel-id', 'tunnel_fixture_01',
            '--control-plane.api-key', 'env:CONTROL_PLANE_API_KEY',
            '--mcp.server-url', 'http://100.88.71.74:21000/mcp',
            '--mcp.oauth-trusted-origin', 'https://ivan-erp-mcp.sptr.space',
            '--mcp.oauth-trusted-origin', 'https://ivan-erp-mcp-idp.sptr.space',
            '--harpoon.oauth-forward-origin', 'https://ivan-erp-mcp.sptr.space',
            '--harpoon.oauth-forward-origin', 'https://ivan-erp-mcp-idp.sptr.space',
            '--harpoon.allow-plaintext-http', '--health.listen-addr', '127.0.0.1:21090'
        )
        (Compare-Object $expected $actual -SyncWindow 0 | Measure-Object).Count | Should Be 0
    }

    It 'constructs the legacy Tailscale fallback argument vector exactly' {
        $cfg = [pscustomobject]@{ tunnel_id = 'tunnel_fixture_01' }
        $McpUrl = 'http://100.88.71.74:21000/mcp'
        $McpOrigin = 'https://ivan-erp-mcp.sptr.space'
        $IssuerOrigin = 'https://ivan-erp-mcp-idp.sptr.space'
        $HealthAddr = '127.0.0.1:21090'
        Set-Variable -Name Profile -Scope Local -Value 'TailscaleFallback'
        $actual = & ([scriptblock]::Create((Get-ProfileArgumentBuilderText)))
        $expected = @(
            '--control-plane.tunnel-id', 'tunnel_fixture_01',
            '--control-plane.api-key', 'env:CONTROL_PLANE_API_KEY',
            '--mcp.server-url', 'http://100.88.71.74:21000/mcp',
            '--mcp.oauth-trusted-origin', 'https://ivan.tail08f9f9.ts.net',
            '--harpoon.allow-plaintext-http', '--health.listen-addr', '127.0.0.1:21090'
        )
        (Compare-Object $expected $actual -SyncWindow 0 | Measure-Object).Count | Should Be 0
    }

    It 'matches only the exact known tunnel executable and full legacy arguments' {
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Get-TunnelProcessArguments')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Test-TunnelProcess')))
        $exe = 'D:\1c\mcp\tunnel\tunnel-client.exe'
        $legacy = 'run --control-plane.tunnel-id tunnel_fixture_01 --control-plane.api-key env:CONTROL_PLANE_API_KEY --mcp.server-url http://100.88.71.74:21000/mcp --mcp.oauth-trusted-origin https://ivan.tail08f9f9.ts.net --harpoon.allow-plaintext-http --health.listen-addr 127.0.0.1:21090'
        $snapshot = @{ Process = @{ ExecutablePath = $exe; CommandLine = '"' + $exe + '" ' + $legacy } }
        (Test-TunnelProcess -State $snapshot -ExecutablePath $exe -ExpectedArguments $legacy) | Should Be $true
        (Test-TunnelProcess -State $snapshot -ExecutablePath $exe -ExpectedArguments ($legacy + ' --unexpected')) | Should Be $false
        (Test-TunnelProcess -State $snapshot -ExecutablePath 'D:\other\tunnel-client.exe' -ExpectedArguments $legacy) | Should Be $false
    }

    It 'atomically replaces a staged file, verifies its backup, and restores the prior bytes' {
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Get-Sha256')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Get-TunnelUpgradeMarkerPath')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Read-TunnelUpgradeMarker')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Write-TunnelUpgradeMarker')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Clear-TunnelUpgradeMarker')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Install-StagedTunnelClient')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Restore-TunnelClient')))
        $script:tunnelInstallLog = New-Object System.Collections.ArrayList
        function Log([string]$Message) { [void]$script:tunnelInstallLog.Add($Message) }
        $root = Join-Path $env:TEMP ('erp-mcp-tunnel-test-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $root | Out-Null
        try {
            $active = Join-Path $root 'active.bin'
            $staged = Join-Path $root 'staged.bin'
            [IO.File]::WriteAllBytes($active, [byte[]](1, 2, 3, 4))
            [IO.File]::WriteAllBytes($staged, [byte[]](9, 8, 7, 6, 5))
            $expectedHash = (Get-FileHash -LiteralPath $staged -Algorithm SHA256).Hash
            $state = Install-StagedTunnelClient -ExpectedPath $active -StagedPath $staged -ExpectedHash $expectedHash
            if (-not $state.ok) {
                throw ('Staged install failed; safe install log: ' + ($script:tunnelInstallLog -join ' | '))
            }
            $state.ok | Should Be $true
            $state.changed | Should Be $true
            (Get-Sha256 $active) | Should Be $expectedHash
            (Test-Path -LiteralPath $state.backup_path) | Should Be $true
            (Get-Sha256 $state.backup_path) | Should Be $state.prior_hash

            (Restore-TunnelClient -ExpectedPath $active -InstallState $state) | Should Be $true
            [Convert]::ToBase64String([IO.File]::ReadAllBytes($active)) |
                Should Be ([Convert]::ToBase64String([byte[]](1, 2, 3, 4)))
        } finally {
            Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    It 'keeps a verified fresh install in place until the Tailscale fallback is attempted' {
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Get-Sha256')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Get-TunnelUpgradeMarkerPath')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Read-TunnelUpgradeMarker')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Write-TunnelUpgradeMarker')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Clear-TunnelUpgradeMarker')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Install-StagedTunnelClient')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Restore-TunnelClient')))
        $script:tunnelInstallLog = New-Object System.Collections.ArrayList
        $script:tunnelProfilesTried = New-Object System.Collections.ArrayList
        $script:fallbackSawVerifiedFreshInstall = $false
        function Log([string]$Message) { [void]$script:tunnelInstallLog.Add($Message) }
        function Get-TunnelListenerState { return $null }
        function Start-TunnelProfile([string]$Profile, [string]$Arguments) {
            [void]$script:tunnelProfilesTried.Add($Profile)
            if ($Profile -eq 'Cloudflare') { return $false }
            $markerPath = Get-TunnelUpgradeMarkerPath -ExpectedPath $ExpectedTunnelClient -ExpectedHash $fixtureHash
            $script:fallbackSawVerifiedFreshInstall = (Test-Path -LiteralPath $ExpectedTunnelClient) -and
                ((Get-Sha256 $ExpectedTunnelClient) -ceq $fixtureHash) -and
                (Test-Path -LiteralPath $markerPath)
            return $script:fallbackSawVerifiedFreshInstall
        }
        $root = Join-Path $env:TEMP ('erp-mcp-tunnel-fresh-test-' + [guid]::NewGuid().ToString('N'))
        $tunnelDir = Join-Path $root 'tunnel'
        New-Item -ItemType Directory -Path $tunnelDir -Force | Out-Null
        try {
            $ExpectedTunnelClient = Join-Path $tunnelDir 'tunnel-client.exe'
            $StagedTunnelClient = Join-Path $tunnelDir 'tunnel-client-v0.0.21.exe'
            [IO.File]::WriteAllBytes($StagedTunnelClient, [byte[]](13, 21, 34, 55, 89))
            $fixtureHash = (Get-FileHash -LiteralPath $StagedTunnelClient -Algorithm SHA256).Hash
            $ExpectedTunnelArguments = 'cloudflare-arguments-fixture'
            $LegacyTunnelArguments = 'tailscale-arguments-fixture'
            $TunnelRunScript = 'D:\fixture\run-tunnel.ps1'
            $startText = Get-FunctionText $stackAst 'Start-ConfiguredTunnelClient'
            $startText = $startText.Replace(
                'E0B2F25D08F24A4DDB7A04F3D43B62F88D4B18A5B20F2E478295CD8F353F21E5', $fixtureHash)
            ($startText -match [regex]::Escape($fixtureHash)) | Should Be $true
            . ([scriptblock]::Create($startText))

            $outcome = Start-ConfiguredTunnelClient
            $outcome.ready | Should Be $true
            $outcome.profile | Should Be 'TailscaleFallback'
            ($script:tunnelProfilesTried -join ',') | Should Be 'Cloudflare,TailscaleFallback'
            $script:fallbackSawVerifiedFreshInstall | Should Be $true
            (Get-Sha256 $ExpectedTunnelClient) | Should Be $fixtureHash
            (Test-Path -LiteralPath (Get-TunnelUpgradeMarkerPath -ExpectedPath $ExpectedTunnelClient -ExpectedHash $fixtureHash)) | Should Be $true
        } finally {
            Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    It 'cleans only a failed fresh install after trying fallback and preserves fallback-before-restore order' {
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Get-Sha256')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Get-TunnelUpgradeMarkerPath')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Read-TunnelUpgradeMarker')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Write-TunnelUpgradeMarker')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Clear-TunnelUpgradeMarker')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Install-StagedTunnelClient')))
        $script:tunnelInstallLog = New-Object System.Collections.ArrayList
        $script:tunnelCallOrder = New-Object System.Collections.ArrayList
        $script:fallbackSawVerifiedFreshInstall = $false
        $script:stopProfileHelperCalls = 0
        function Log([string]$Message) { [void]$script:tunnelInstallLog.Add($Message) }
        function Get-TunnelListenerState { return $null }
        $restoreText = Get-FunctionText $stackAst 'Restore-TunnelClient'
        $restoreText = $restoreText.Replace('function Restore-TunnelClient(', 'function Restore-TunnelClient-Real(')
        ($restoreText -match 'function Restore-TunnelClient-Real') | Should Be $true
        . ([scriptblock]::Create($restoreText))
        function Restore-TunnelClient([string]$ExpectedPath, $InstallState) {
            [void]$script:tunnelCallOrder.Add('Restore')
            return Restore-TunnelClient-Real -ExpectedPath $ExpectedPath -InstallState $InstallState
        }
        function Stop-TunnelProfileProcess([string]$ExecutablePath, [string]$ExpectedArguments) {
            $script:stopProfileHelperCalls++
            [void]$script:tunnelCallOrder.Add('Stop-TunnelProfileProcess')
            return $true
        }
        function Start-TunnelProfile([string]$Profile, [string]$Arguments) {
            [void]$script:tunnelCallOrder.Add($Profile)
            if ($Profile -eq 'TailscaleFallback') {
                $markerPath = Get-TunnelUpgradeMarkerPath -ExpectedPath $ExpectedTunnelClient -ExpectedHash $fixtureHash
                $script:fallbackSawVerifiedFreshInstall = (Test-Path -LiteralPath $ExpectedTunnelClient) -and
                    ((Get-Sha256 $ExpectedTunnelClient) -ceq $fixtureHash) -and
                    (Test-Path -LiteralPath $markerPath)
            }
            return $false
        }

        $root = Join-Path $env:TEMP ('erp-mcp-tunnel-fresh-cleanup-test-' + [guid]::NewGuid().ToString('N'))
        $tunnelDir = Join-Path $root 'tunnel'
        New-Item -ItemType Directory -Path $tunnelDir -Force | Out-Null
        try {
            $ExpectedTunnelClient = Join-Path $tunnelDir 'tunnel-client.exe'
            $StagedTunnelClient = Join-Path $tunnelDir 'tunnel-client-v0.0.21.exe'
            $unrelatedFile = Join-Path $tunnelDir 'operator.bin'
            [IO.File]::WriteAllBytes($StagedTunnelClient, [byte[]](13, 21, 34, 55, 89))
            [IO.File]::WriteAllBytes($unrelatedFile, [byte[]](3, 5, 8, 13))
            $fixtureHash = (Get-FileHash -LiteralPath $StagedTunnelClient -Algorithm SHA256).Hash
            $unrelatedHash = (Get-FileHash -LiteralPath $unrelatedFile -Algorithm SHA256).Hash
            $ExpectedTunnelArguments = 'cloudflare-arguments-fixture'
            $LegacyTunnelArguments = 'tailscale-arguments-fixture'
            $TunnelRunScript = 'D:\fixture\run-tunnel.ps1'
            $configuredText = Get-FunctionText $stackAst 'Start-ConfiguredTunnelClient'
            $fallbackOffset = $configuredText.IndexOf("Start-TunnelProfile -Profile 'TailscaleFallback'", [StringComparison]::Ordinal)
            $stopOffset = $configuredText.IndexOf('Stop-TunnelProfileProcess', [StringComparison]::Ordinal)
            $restoreOffset = $configuredText.IndexOf('Restore-TunnelClient', [StringComparison]::Ordinal)
            ($fallbackOffset -ge 0 -and $fallbackOffset -lt $stopOffset -and $stopOffset -lt $restoreOffset) | Should Be $true
            $startText = $configuredText.Replace(
                'E0B2F25D08F24A4DDB7A04F3D43B62F88D4B18A5B20F2E478295CD8F353F21E5', $fixtureHash)
            . ([scriptblock]::Create($startText))

            $outcome = Start-ConfiguredTunnelClient
            $outcome.ready | Should Be $false
            $outcome.profile | Should Be 'DOWN'
            ($script:tunnelCallOrder -join ',') | Should Be 'Cloudflare,TailscaleFallback,Stop-TunnelProfileProcess,Restore'
            $script:stopProfileHelperCalls | Should Be 1
            $script:fallbackSawVerifiedFreshInstall | Should Be $true
            (Test-Path -LiteralPath $ExpectedTunnelClient) | Should Be $false
            (Test-Path -LiteralPath (Get-TunnelUpgradeMarkerPath -ExpectedPath $ExpectedTunnelClient -ExpectedHash $fixtureHash)) | Should Be $false
            (Get-FileHash -LiteralPath $unrelatedFile -Algorithm SHA256).Hash | Should Be $unrelatedHash
        } finally {
            Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    It 'refuses to stop a listener whose executable arguments do not match the expected profile' {
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Get-TunnelProcessArguments')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Test-TunnelProcess')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Stop-TunnelProfileProcess')))
        $script:unverifiedListenerLog = New-Object System.Collections.ArrayList
        $script:stopExactCalls = 0
        function Log([string]$Message) { [void]$script:unverifiedListenerLog.Add($Message) }
        $exe = Join-Path $env:TEMP 'tunnel-client-fixture.exe'
        function Get-TunnelListenerState {
            return [pscustomobject]@{
                Process = [pscustomobject]@{
                    ExecutablePath = $exe
                    CommandLine = '"' + $exe + '" unexpected-profile-arguments'
                }
                Listener = [pscustomobject]@{ OwningProcess = 12345 }
            }
        }
        function Stop-ExactTunnelProcess($Snapshot, [string]$ExecutablePath, [string]$ExpectedArguments) {
            $script:stopExactCalls++
            return $true
        }

        $stopped = Stop-TunnelProfileProcess -ExecutablePath $exe -ExpectedArguments 'expected-profile-arguments'
        $stopped | Should Be $false
        $script:stopExactCalls | Should Be 0
        (($script:unverifiedListenerLog -join "`n") -match 'unverified identity') | Should Be $true
    }

    It 'falls back when starting the configured tunnel process throws and logs only safe failure metadata' {
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Start-TunnelProfile')))
        $script:tunnelStartLog = New-Object System.Collections.ArrayList
        function Log([string]$Message) { [void]$script:tunnelStartLog.Add($Message) }
        function Start-Hidden([string]$FileName, [string[]]$Args2, [string]$WorkingDirectory, [string]$LogName) {
            throw [InvalidOperationException]::new('STARTUP_SENTINEL_MUST_NOT_BE_LOGGED')
        }

        $started = Start-TunnelProfile -Profile 'Cloudflare' -Arguments 'fixture-args'
        $started | Should Be $false
        $joinedLog = $script:tunnelStartLog -join "`n"
        $joinedLog | Should Match 'profile process could not be started; profile=Cloudflare error_type=InvalidOperationException hresult=0x'
        $joinedLog | Should Not Match 'STARTUP_SENTINEL_MUST_NOT_BE_LOGGED'
    }

    It 'recovers a pending install marker and restores its previous binary on the next install pass' {
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Get-Sha256')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Get-TunnelUpgradeMarkerPath')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Read-TunnelUpgradeMarker')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Write-TunnelUpgradeMarker')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Clear-TunnelUpgradeMarker')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Install-StagedTunnelClient')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Restore-TunnelClient')))
        $script:tunnelInstallLog = New-Object System.Collections.ArrayList
        function Log([string]$Message) { [void]$script:tunnelInstallLog.Add($Message) }
        $root = Join-Path $env:TEMP ('erp-mcp-tunnel-recovery-test-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $root | Out-Null
        try {
            $active = Join-Path $root 'active.bin'
            $staged = Join-Path $root 'staged.bin'
            [IO.File]::WriteAllBytes($active, [byte[]](9, 8, 7, 6, 5))
            [IO.File]::WriteAllBytes($staged, [byte[]](9, 8, 7, 6, 5))
            $priorBytes = [byte[]](1, 2, 3, 4)
            $priorTemp = Join-Path $root 'prior-temp.bin'
            [IO.File]::WriteAllBytes($priorTemp, $priorBytes)
            $priorHash = (Get-FileHash -LiteralPath $priorTemp -Algorithm SHA256).Hash
            $backup = $active + '.pre-v0.0.21.' + $priorHash.Substring(0, 12)
            Move-Item -LiteralPath $priorTemp -Destination $backup
            $targetHash = (Get-FileHash -LiteralPath $staged -Algorithm SHA256).Hash
            (Get-FileHash -LiteralPath $backup -Algorithm SHA256).Hash | Should Be $priorHash
            $interruptedState = [ordered]@{
                prior_exists = $true; prior_hash = $priorHash; backup_path = $backup
            }
            $markerPath = Write-TunnelUpgradeMarker -ExpectedPath $active -ExpectedHash $targetHash -InstallState $interruptedState
            (Test-Path -LiteralPath $markerPath) | Should Be $true

            # Model interruption after target bytes replace the old client, before readiness clears the marker.
            $recoveredState = Install-StagedTunnelClient -ExpectedPath $active -StagedPath $staged -ExpectedHash $targetHash
            $recoveredState.ok | Should Be $true
            $recoveredState.changed | Should Be $false
            $recoveredState.pending_marker_path | Should Be $markerPath
            $recoveredState.rollback_available | Should Be $true
            $recoveredState.prior_hash | Should Be $priorHash
            $recoveredState.backup_path | Should Be $backup
            (Test-Path -LiteralPath $markerPath) | Should Be $true

            (Restore-TunnelClient -ExpectedPath $active -InstallState $recoveredState) | Should Be $true
            (Get-FileHash -LiteralPath $active -Algorithm SHA256).Hash | Should Be $priorHash
            (Test-Path -LiteralPath $markerPath) | Should Be $false
        } finally {
            Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    It 'rejects a self-consistent pending marker whose rollback file is outside the deterministic adjacent path' {
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Get-Sha256')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Get-TunnelUpgradeMarkerPath')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Read-TunnelUpgradeMarker')))
        $root = Join-Path $env:TEMP ('erp-mcp-tunnel-marker-path-test-' + [guid]::NewGuid().ToString('N'))
        $outsideDirectory = Join-Path $root 'other'
        New-Item -ItemType Directory -Path $outsideDirectory -Force | Out-Null
        try {
            $active = Join-Path $root 'active.bin'
            $outsideBackup = Join-Path $outsideDirectory 'backup.bin'
            [IO.File]::WriteAllBytes($active, [byte[]](9, 8, 7, 6))
            [IO.File]::WriteAllBytes($outsideBackup, [byte[]](1, 2, 3, 4, 5))
            $targetHash = (Get-FileHash -LiteralPath $active -Algorithm SHA256).Hash
            $priorHash = (Get-FileHash -LiteralPath $outsideBackup -Algorithm SHA256).Hash
            $markerPath = Get-TunnelUpgradeMarkerPath -ExpectedPath $active -ExpectedHash $targetHash
            $markerDocument = [ordered]@{
                schema_version = 1
                expected_path = [IO.Path]::GetFullPath($active)
                target_hash = $targetHash
                prior_exists = $true
                prior_hash = $priorHash
                backup_path = [IO.Path]::GetFullPath($outsideBackup)
            }
            [IO.File]::WriteAllText($markerPath, ($markerDocument | ConvertTo-Json -Compress), [Text.UTF8Encoding]::new($false))

            $read = Read-TunnelUpgradeMarker -ExpectedPath $active -ExpectedHash $targetHash
            $read.exists | Should Be $true
            $read.valid | Should Be $false
            (Test-Path -LiteralPath $outsideBackup) | Should Be $true
            (Get-Sha256 $outsideBackup) | Should Be $priorHash
        } finally {
            Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    It 'rejects a staged file whose bytes do not match the pinned hash without changing the active file' {
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Get-Sha256')))
        . ([scriptblock]::Create((Get-FunctionText $stackAst 'Install-StagedTunnelClient')))
        $script:tunnelInstallLog = New-Object System.Collections.ArrayList
        function Log([string]$Message) { [void]$script:tunnelInstallLog.Add($Message) }
        $root = Join-Path $env:TEMP ('erp-mcp-tunnel-hash-test-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $root | Out-Null
        try {
            $active = Join-Path $root 'active.bin'
            $staged = Join-Path $root 'staged.bin'
            [IO.File]::WriteAllBytes($active, [byte[]](1, 2, 3, 4))
            [IO.File]::WriteAllBytes($staged, [byte[]](9, 8, 7, 6, 5))
            $state = Install-StagedTunnelClient -ExpectedPath $active -StagedPath $staged -ExpectedHash ('0' * 64)
            $state.ok | Should Be $false
            $state.changed | Should Be $false
            ($script:tunnelInstallLog -join ' | ') | Should Match 'staged upgrade rejected because SHA256 did not match the pinned release'
            (Get-Sha256 $active) | Should Be (Get-FileHash -LiteralPath $active -Algorithm SHA256).Hash
            [Convert]::ToBase64String([IO.File]::ReadAllBytes($active)) |
                Should Be ([Convert]::ToBase64String([byte[]](1, 2, 3, 4)))
        } finally {
            Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    It 'throws when exactly one tunnel config/key file exists or a configured tunnel is unready' {
        $guard = $stackAst.Find({
            param($node)
            $node -is [System.Management.Automation.Language.IfStatementAst] -and
                $node.Extent.Text -match "throw 'TUNNEL_CLIENT_NOT_READY'"
        }, $true)
        ($null -ne $guard) | Should Be $true
        $guard.Extent.Text | Should Match '\$tunnelConfigExists'
        $guard.Extent.Text | Should Match '\$tunnelKeyExists'
        $guard.Extent.Text | Should Match '\$tunnelReady'
        $filePairs = @(
            [pscustomobject]@{ Config = $true; Key = $false },
            [pscustomobject]@{ Config = $false; Key = $true },
            [pscustomobject]@{ Config = $true; Key = $true }
        )
        foreach ($pair in $filePairs) {
            $tunnelConfigExists = $pair.Config
            $tunnelKeyExists = $pair.Key
            $tunnelReady = $false
            { & ([scriptblock]::Create($guard.Extent.Text)) } | Should Throw 'TUNNEL_CLIENT_NOT_READY'
        }
        $summary = $stackAst.Find({
            param($node)
            $node -is [System.Management.Automation.Language.CommandAst] -and
                $node.GetCommandName() -eq 'Log' -and
                $node.Extent.Text -match 'tunnel_profile=.*tunnel_control_plane_ready='
        }, $true)
        ($null -ne $summary) | Should Be $true
        $stackText | Should Match 'tunnel\s*=\s*21090'
    }

    It 'terminates only through the retained verified process handle' {
        $stopText = Get-FunctionText $stackAst 'Stop-ExactTunnelProcess'
        $stopText | Should Match '\$processHandle = \[System\.Diagnostics\.Process\]::GetProcessById'
        $stopText | Should Match '\$processHandle\.Kill\(\)'
        $stopText | Should Not Match 'Stop-Process\s+-Id'
    }

    It 'has no PowerShell syntax errors in either runtime script' {
        $stackErrors.Count | Should Be 0
        $runnerErrors.Count | Should Be 0
    }
}
