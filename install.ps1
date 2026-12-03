# SPDX-License-Identifier: Apache-2.0

#Requires -Version 5.1
[CmdletBinding()]
param(
    [string] $Version,
    [ValidateNotNullOrEmpty()]
    [string] $InstallDir,
    [ValidateNotNullOrEmpty()]
    [string] $ReleaseDirectory,
    [switch] $AddToPath
)

# Dot-sourcing defines functions only. The fixture suite mocks the transport
# here; the public installer does not accept alternate endpoints or checksums.
function Get-ProoflineTool([string] $Name) {
    $tool = Get-Command $Name -CommandType Application -TotalCount 1 -ErrorAction SilentlyContinue
    if (-not $tool) {
        $purpose = if ($Name -like 'curl*') { ' (required for online installation; see -ReleaseDirectory for offline use)' } else { ' (required to read the release archive)' }
        throw "Cannot find $Name on PATH$purpose."
    }
    return $tool.Source
}

function Invoke-ProoflineCurl([string] $Curl, [string[]] $Arguments) {
    & $Curl @Arguments | Out-Null
    return $LASTEXITCODE
}

function Save-ProoflineReleaseFile([string] $Curl, [string] $Url, [string] $File) {
    $arguments = @('--disable', '--proto', '=https', '--proto-redir', '=https',
        '--tlsv1.2', '--fail', '--silent', '--show-error', '--location',
        '--connect-timeout', '15', '--max-time', '180', '--output', $File, '--', $Url)
    $exitCode = Invoke-ProoflineCurl $Curl $arguments
    if ($exitCode -eq 22) {
        throw "Release file unavailable (HTTP failure): $Url. Check the version and Windows assets."
    }
    if ($exitCode -ne 0) {
        throw "Download failed (curl exit $exitCode). Check your connection and retry. URL: $Url"
    }
}

function Get-ProoflinePathValue([string] $Current, [string] $Directory, [switch] $ExpandEntries) {
    foreach ($entry in ($Current -split ';')) {
        $entryPath = $entry.Trim().Trim('"')
        if ($ExpandEntries) { $entryPath = [Environment]::ExpandEnvironmentVariables($entryPath) }
        if ($entryPath.TrimEnd([char[]] @('\', '/')) -ieq $Directory.TrimEnd([char[]] @('\', '/'))) {
            return $Current
        }
    }
    if (-not $Current) { return $Directory }
    if ($Current.EndsWith(';')) { return $Current + $Directory }
    return "$Current;$Directory"
}

function Add-ProoflineUserPath([string] $Directory) {
    # Read the unexpanded value and keep REG_EXPAND_SZ when already present.
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')
    try {
        $raw = $key.GetValue('Path', $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        if ($null -eq $raw) {
            $kind = [Microsoft.Win32.RegistryValueKind]::ExpandString
        } else {
            $kind = $key.GetValueKind('Path')
            if ($kind -notin @([Microsoft.Win32.RegistryValueKind]::String, [Microsoft.Win32.RegistryValueKind]::ExpandString)) {
                throw 'The existing user PATH is not a string registry value.'
            }
        }
        $next = Get-ProoflinePathValue $raw $Directory -ExpandEntries:($kind -eq [Microsoft.Win32.RegistryValueKind]::ExpandString)
        if ($next -cne $raw) {
            # A second read detects some concurrent changes by unrelated editors.
            # The registry read and write are not an atomic compare-and-exchange.
            $current = $key.GetValue('Path', $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
            if ($current -cne $raw -or ($null -ne $current -and $key.GetValueKind('Path') -ne $kind)) {
                throw 'The user PATH changed concurrently. Retry once other PATH editors are closed.'
            }
            $key.SetValue('Path', $next, $kind)
        }
    } finally {
        $key.Dispose()
    }
    $env:Path = Get-ProoflinePathValue $env:Path $Directory
}

function Remove-ProoflineStagingItem([string] $Path, [switch] $Recurse) {
    try {
        if (Test-Path -LiteralPath $Path) {
            Remove-Item -LiteralPath $Path -Recurse:$Recurse -Force -ErrorAction Stop
        }
    } catch {
        Write-Warning "Could not clean up installer staging at ${Path}: $_" -WarningAction Continue
    }
}

function Expand-ProoflineExecutable([string] $Tar, [string] $Work) {
    $limit = 64MB
    $startInfo = New-Object System.Diagnostics.ProcessStartInfo
    $startInfo.FileName = $Tar
    $startInfo.WorkingDirectory = $Work
    # Fixed relative names avoid shell quoting and prevent archive-directed writes.
    $startInfo.Arguments = '-xOzf proofline-x86_64-pc-windows-msvc.tar.gz -- proofline.exe'
    $startInfo.UseShellExecute = $false
    $startInfo.RedirectStandardOutput = $true
    $startInfo.CreateNoWindow = $true
    $process = [System.Diagnostics.Process]::Start($startInfo)
    try {
        $inputStream = $process.StandardOutput.BaseStream
        $outputStream = [IO.File]::Open((Join-Path $Work 'proofline.exe'), [IO.FileMode]::CreateNew)
        try {
            $buffer = New-Object byte[] 65536
            while (($count = $inputStream.Read($buffer, 0, $buffer.Length)) -gt 0) {
                if ($outputStream.Length + $count -gt $limit) {
                    throw 'Expanded proofline.exe exceeds the 64 MiB extraction limit.'
                }
                $outputStream.Write($buffer, 0, $count)
            }
        } finally {
            $outputStream.Dispose()
        }
        $process.WaitForExit()
        if ($process.ExitCode -ne 0) {
            throw 'Could not extract proofline.exe from the verified archive.'
        }
    } finally {
        # A rejected archive may still have an extractor blocked on its stdout pipe.
        try {
            if (-not $process.HasExited) {
                try { $process.Kill() }
                catch [InvalidOperationException] { if (-not $process.HasExited) { throw } }
            }
            $process.WaitForExit()
        } finally {
            $process.Dispose()
        }
    }
}

function Install-Proofline {
    [CmdletBinding()]
    param(
        [string] $Version,
        [ValidateNotNullOrEmpty()]
        [string] $InstallDir,
        [ValidateNotNullOrEmpty()]
        [string] $ReleaseDirectory,
        [switch] $AddToPath
    )

    Set-StrictMode -Version Latest
    $ErrorActionPreference = 'Stop'
    # Handle native tool exit codes explicitly in both Windows PowerShell and PowerShell 7.
    $PSNativeCommandUseErrorActionPreference = $false
    $archiveName = 'proofline-x86_64-pc-windows-msvc.tar.gz'
    $versionNumber = '[0-9]+\.[0-9]+\.[0-9]+'

    function Get-ExpectedHash([string] $File) {
        $name = [Regex]::Escape($archiveName)
        $hashes = @(
            foreach ($line in Get-Content -LiteralPath $File) {
                if ($line -cmatch "^([0-9a-fA-F]{64})[ \t]+\*?${name}\z") {
                    $Matches[1]
                }
            }
        )
        if ($hashes.Count -ne 1) {
            throw "SHA256SUMS must contain exactly one valid checksum for $archiveName."
        }
        return $hashes[0]
    }

    if ($PSBoundParameters.ContainsKey('Version') -and $Version -cnotmatch "^v?${versionNumber}\z") {
        throw 'Use a release version such as 0.11.12 or v0.11.12.'
    }
    if ($ReleaseDirectory -and $PSBoundParameters.ContainsKey('Version')) {
        throw 'Use either -Version or -ReleaseDirectory, not both.'
    }

    $windows = [Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT
    $tar = Get-ProoflineTool $(if ($windows) { 'tar.exe' } else { 'tar' })
    if (-not $ReleaseDirectory) {
        $curl = Get-ProoflineTool $(if ($windows) { 'curl.exe' } else { 'curl' })
    }
    if (-not $PSBoundParameters.ContainsKey('InstallDir')) {
        if ($env:LOCALAPPDATA -notmatch '^(?:[A-Za-z]:[\\/]|\\\\[^\\/]+[\\/][^\\/]+)') {
            throw 'LOCALAPPDATA must be an absolute Windows directory, or specify -InstallDir.'
        }
        $InstallDir = Join-Path $env:LOCALAPPDATA 'Proofline\bin'
    }
    $provider = $null
    $drive = $null
    $destinationDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath(
        $InstallDir, [ref] $provider, [ref] $drive
    )
    if ($provider.Name -ne 'FileSystem') { throw '-InstallDir must be a filesystem directory.' }
    if ($AddToPath -and $destinationDir -match '[;"%]') {
        throw '-AddToPath requires an installation path without semicolons, quotes or percent signs.'
    }
    $destination = Join-Path $destinationDir 'proofline.exe'
    $work = Join-Path ([System.IO.Path]::GetTempPath()) ("proofline-download-" + [Guid]::NewGuid())
    $staged = $null
    $backup = $null
    $keepBackup = $false
    $mutex = $null
    $ownsMutex = $false
    try {
        [void] [System.IO.Directory]::CreateDirectory($work)
        $archive = Join-Path $work $archiveName
        $checksums = Join-Path $work 'SHA256SUMS'
        if ($ReleaseDirectory) {
            foreach ($name in @($archiveName, 'SHA256SUMS')) {
                $source = Join-Path $ReleaseDirectory $name
                if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
                    throw "Offline release file is missing: $source"
                }
                Copy-Item -LiteralPath $source -Destination $work
            }
            $label = 'from local release files'
        } else {
            if (-not $Version) {
                $metadata = Join-Path $work 'release.json'
                Save-ProoflineReleaseFile $curl 'https://api.github.com/repos/prooflinedev/cli/releases/latest' $metadata
                try {
                    $json = Get-Content -LiteralPath $metadata -Raw
                    # ConvertFrom-Json can unwrap a one-element top-level array.
                    if ($json -notmatch '^\s*\{') { throw 'Expected a JSON object.' }
                    $releaseInfo = $json | ConvertFrom-Json
                    if ($releaseInfo -isnot [pscustomobject]) { throw 'Expected a JSON object.' }
                    $Version = $releaseInfo.PSObject.Properties['tag_name'].Value
                    if ($Version -isnot [string] -or $Version -cnotmatch "^v${versionNumber}\z") {
                        throw 'Expected a stable release tag.'
                    }
                } catch {
                    throw 'GitHub did not return valid Proofline release metadata. Retry or specify -Version.'
                }
            }
            $tag = 'v' + ($Version -creplace '^v', '')
            $release = "https://github.com/prooflinedev/cli/releases/download/$tag"
            Save-ProoflineReleaseFile $curl "$release/SHA256SUMS" $checksums
            Save-ProoflineReleaseFile $curl "$release/$archiveName" $archive
            $label = $tag
        }

        $expected = Get-ExpectedHash $checksums
        $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $archive).Hash
        if ($expected -ne $actual) {
            throw 'The archive does not match SHA256SUMS. Nothing was installed.'
        }

        # Official archives contain one root-level executable; extract nothing else.
        $entries = @(& $tar -tvzf $archive)
        if ($LASTEXITCODE -ne 0 -or $entries.Count -ne 1 -or $entries[0] -cnotmatch '^-.*[ \t]proofline\.exe\z') {
            throw "$archiveName must contain only the root-level proofline.exe."
        }
        Expand-ProoflineExecutable $tar $work
        $candidate = Get-Item -LiteralPath (Join-Path $work 'proofline.exe') -Force
        if ($candidate.PSIsContainer -or $candidate.Length -eq 0 -or
            ($candidate.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
            throw 'The archive did not contain a nonempty regular proofline.exe.'
        }

        # Serialize publication (including optional PATH changes) per user.
        # The lock does not cover the network, and leaves no lock file behind.
        if ($windows) {
            $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
            try { $mutexName = "Global\Proofline-WindowsInstaller-$($identity.User.Value)" }
            finally { $identity.Dispose() }
            $mutex = New-Object System.Threading.Mutex($false, $mutexName)
            try { $ownsMutex = $mutex.WaitOne(30000) }
            catch [System.Threading.AbandonedMutexException] { $ownsMutex = $true }
            if (-not $ownsMutex) { throw 'Another Proofline installation is finishing. Retry shortly.' }
        }

        try {
            [void] [System.IO.Directory]::CreateDirectory($destinationDir)
        } catch {
            throw "Cannot create installation folder $destinationDir. Check permissions or choose -InstallDir."
        }
        $unchanged = [System.IO.File]::Exists($destination) -and
            (Get-FileHash -Algorithm SHA256 -LiteralPath $candidate.FullName).Hash -eq
            (Get-FileHash -Algorithm SHA256 -LiteralPath $destination).Hash
        if ($unchanged) {
            Write-Output "Proofline $label is already installed at $destination (identical verified executable)."
        } else {
            $stem = ".proofline-" + [Guid]::NewGuid()
            $staged = Join-Path $destinationDir "$stem.tmp"
            $backup = Join-Path $destinationDir "$stem.bak"
            try {
                [System.IO.File]::Copy($candidate.FullName, $staged)
                if ([System.IO.File]::Exists($destination)) {
                    [System.IO.File]::Replace($staged, $destination, $backup)
                } else {
                    [System.IO.File]::Move($staged, $destination)
                }
            } catch {
                if ([System.IO.File]::Exists($backup)) {
                    try {
                        # On a failed replacement keep the original, including after a partial OS error.
                        if ([System.IO.File]::Exists($destination)) {
                            [System.IO.File]::Replace($backup, $destination, [NullString]::Value)
                        } else {
                            [System.IO.File]::Move($backup, $destination)
                        }
                    } catch {
                        $keepBackup = $true
                        throw "Could not restore the previous executable. It is backed up at $backup."
                    }
                }
                throw "Could not replace $destination. Close running Proofline processes and check folder permissions, then retry."
            }
            Write-Output "Installed Proofline $label at $destination"
        }
        if ($AddToPath) {
            try {
                Add-ProoflineUserPath $destinationDir
                Write-Output 'User PATH is configured. If a new terminal does not see it, sign out and back in.'
            } catch {
                Write-Warning "Proofline is installed, but user PATH could not be updated: $_"
            }
        } else {
            Write-Output 'PATH was not changed. To add it to your user PATH, rerun with -AddToPath.'
        }
        $quoted = $destination.Replace("'", "''")
        Write-Output "Verify the install: & '$quoted' --version"
    } finally {
        foreach ($path in @($staged, $backup)) {
            if ($path -and -not ($keepBackup -and $path -eq $backup)) {
                Remove-ProoflineStagingItem $path
            }
        }
        Remove-ProoflineStagingItem $work -Recurse
        if ($mutex) {
            if ($ownsMutex) { $mutex.ReleaseMutex() }
            $mutex.Dispose()
        }
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    $architecture = if ($env:PROCESSOR_ARCHITEW6432) {
        $env:PROCESSOR_ARCHITEW6432
    } else {
        $env:PROCESSOR_ARCHITECTURE
    }
    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT -or
        $architecture -ne 'AMD64') {
        throw 'This installer supports Windows x64 only.'
    }
    Install-Proofline @PSBoundParameters
}
