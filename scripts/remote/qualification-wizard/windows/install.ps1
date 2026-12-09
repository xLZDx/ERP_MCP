[CmdletBinding()]
param(
    [string]$StateDirectory = (Join-Path $env:LOCALAPPDATA 'ERP_MCP\qualification'),
    [Parameter(ValueFromRemainingArguments = $true)] [string[]]$WizardArguments = @()
)

$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
$windowsCaption = (Get-CimInstance Win32_OperatingSystem).Caption
if ($windowsCaption -match 'Windows Server') {
    throw 'Windows Server is not supported by Docker Desktop. Use the Linux package on a dedicated Linux host.'
}

function Confirm-Install([string]$Prompt) {
    return ((Read-Host "$Prompt [y/N]").Trim().ToLowerInvariant() -in @('y', 'yes'))
}

function Refresh-ProcessPath {
    $machinePath = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = "$machinePath;$userPath"
}

function Invoke-WingetInstall([string]$PackageId) {
    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if (-not $winget) { throw "winget is unavailable. Install $PackageId from its official source, then rerun this package." }
    & $winget.Source install --id $PackageId --exact --interactive
    if ($LASTEXITCODE -ne 0) { throw "Interactive installation failed or was cancelled: $PackageId" }
    Refresh-ProcessPath
}

function Find-PythonExecutable {
    $candidates = @()
    $launcher = Get-Command py -ErrorAction SilentlyContinue
    if ($launcher) {
        $launcherOutput = & $launcher.Source -0p 2>$null
        foreach ($line in $launcherOutput) {
            if ($line -match '^\s*(?:-V:|-)(?<version>\d+(?:\.\d+)+)(?:-\d+)?\s+\*?\s*(?<path>.+?)\s*$') {
                $version = [version]$Matches.version
                $path = $Matches.path.Trim('"')
                if ($version -ge [version]'3.12' -and (Test-Path -LiteralPath $path -PathType Leaf)) {
                    $candidates += [pscustomobject]@{ Version = $version; Path = $path }
                }
            }
        }
    }

    foreach ($candidate in ($candidates | Sort-Object -Property Version -Descending)) {
        & $candidate.Path -c 'import sys; raise SystemExit(sys.version_info < (3, 12))' 2>$null
        if ($LASTEXITCODE -eq 0) { return $candidate.Path }
    }

    foreach ($name in @('python', 'python3')) {
        $command = Get-Command $name -ErrorAction SilentlyContinue
        if (-not $command -or $command.Source -like '*\Microsoft\WindowsApps\*') { continue }
        & $command.Source -c 'import sys; raise SystemExit(sys.version_info < (3, 12))' 2>$null
        if ($LASTEXITCODE -eq 0) { return $command.Source }
    }
    return $null
}

$pythonExecutable = Find-PythonExecutable
if (-not $pythonExecutable) {
    if (-not (Confirm-Install 'Python 3.12 or newer is missing. Install Python 3.12 from the configured winget source now?')) {
        throw 'Python 3.12 or newer is required to continue.'
    }
    Invoke-WingetInstall 'Python.Python.3.12'
    $pythonExecutable = Find-PythonExecutable
}
if (-not $pythonExecutable) {
    throw 'Python 3.12 is required. Finish its installer, open a new PowerShell window, and rerun this package.'
}

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Host 'Docker Desktop is required. Windows Server is not supported by Docker Desktop.'
    Write-Host 'For commercial use, Docker Desktop needs a paid subscription in organizations with over 250 employees OR over $10 million USD annual revenue.'
    if (-not (Confirm-Install 'Install Docker Desktop from the configured winget source now?')) {
        throw 'Docker Desktop installation was declined; install it and rerun this package.'
    }
    Invoke-WingetInstall 'Docker.DockerDesktop'
    throw 'Docker Desktop was installed. Start it, enable Linux containers, wait until it is ready, then rerun this package.'
}

$wizard = Join-Path $PSScriptRoot '..\..\qualification_wizard.py'
& $pythonExecutable $wizard --state-dir $StateDirectory @WizardArguments
exit $LASTEXITCODE
