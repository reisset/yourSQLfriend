# yourSQLfriend installer for Windows
# Usage: irm https://raw.githubusercontent.com/reisset/yourSQLfriend/main/install.ps1 | iex
#
# No Python needed: the installer uses uv (https://docs.astral.sh/uv/), which
# downloads its own private copy of Python if your computer doesn't have one.
#   1. Installs uv if it isn't already there.
#   2. Installs yourSQLfriend with uv (or upgrades it if already installed).
#   3. Makes the 'yoursqlfriend' command available in new terminals.
# If you already installed yourSQLfriend with pipx, it is upgraded with pipx
# instead, so your existing setup keeps working.
#
# Re-running the one-liner is always safe: it upgrades an existing install.
#
# Must run on Windows PowerShell 5.1 AND PowerShell 7: no &&, ||, ternaries or ??.
# Everything runs inside Install-YourSQLfriend so that, under `irm | iex`,
# a failure never calls `exit` (which would close the user's terminal window)
# and no variables or preferences leak into the user's session.

function Install-YourSQLfriend {
    $ErrorActionPreference = "Stop"

    $Package = "yoursqlfriend"
    # The Python version uv uses for the app: "3.12" means any 3.12.x (uv picks
    # the newest patch). It is the tested minimum from pyproject.toml and the version
    # CI tests, so a brand-new Python release can't surprise anyone.
    $PythonRequest = "3.12"
    $UvInstallUrl = "https://astral.sh/uv/install.ps1"
    $UvDocsUrl = "https://docs.astral.sh/uv/getting-started/installation/"

    # --- Helper: run a native executable and return its exit code.
    #     Two PS 5.1 traps avoided here:
    #     1) We do NOT use 2>&1 - redirecting a native command's stderr with 2>&1
    #        wraps each stderr line in an ErrorRecord (NativeCommandError), which
    #        trips $ErrorActionPreference = "Stop" even when the process exits 0.
    #        Stderr flows to the console normally; success is judged by $LASTEXITCODE.
    #     2) We pipe stdout via Out-Host rather than letting it fall through to the
    #        function's output stream. In PS, *everything* on the success/output stream
    #        becomes the function's return value - including stdout lines from the child
    #        process. Without Out-Host, the caller's $rc would be an array of stdout
    #        strings plus the exit code integer, making $rc -ne 0 a filter (truthy) even
    #        on success. Out-Host writes to the console and stays off the output stream.
    function Invoke-Native {
        param(
            [string]$Exe,
            [string[]]$Arguments,
            [switch]$Silent   # suppress both stdout and stderr (use sparingly)
        )
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"   # prevent PS from treating stderr as fatal
        try {
            if ($Silent) {
                & $Exe @Arguments >$null 2>$null
            } else {
                & $Exe @Arguments | Out-Host
            }
            return $LASTEXITCODE
        } catch {
            return 1   # e.g. the executable doesn't exist
        } finally {
            $ErrorActionPreference = $prev
        }
    }

    # --- Helper: run a native executable and return its stdout as one string
    #     ("" if it fails or doesn't exist). Stderr is discarded.
    function Get-NativeOutput {
        param([string]$Exe, [string[]]$Arguments)
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $out = & $Exe @Arguments 2>$null
            if ($LASTEXITCODE -ne 0) { return "" }
            return ($out | Out-String)
        } catch {
            return ""
        } finally {
            $ErrorActionPreference = $prev
        }
    }

    function Test-CommandExists {
        param([string]$Name)
        return [bool](Get-Command $Name -ErrorAction SilentlyContinue)
    }

    # Prepend a directory to this session's PATH (if it exists and isn't there yet).
    # Under `irm | iex` this also fixes PATH for the terminal the user is sitting in.
    function Add-SessionPath {
        param([string]$Dir)
        if (-not $Dir) { return }
        if (-not (Test-Path -LiteralPath $Dir -PathType Container)) { return }
        $parts = $env:PATH -split ";"
        if ($parts -contains $Dir) { return }
        $env:PATH = "$Dir;$env:PATH"
    }

    # Where uv's own installer puts uv.exe (newest builds use ~\.local\bin,
    # older ones ~\.cargo\bin; XDG/UV_INSTALL_DIR overrides are honoured).
    function Add-UvDirsToPath {
        Add-SessionPath (Join-Path $HOME ".cargo\bin")
        Add-SessionPath (Join-Path $HOME ".local\bin")
        if ($env:XDG_DATA_HOME) { Add-SessionPath (Join-Path $env:XDG_DATA_HOME "..\bin") }
        Add-SessionPath $env:XDG_BIN_HOME
        if ($env:UV_INSTALL_DIR) {
            Add-SessionPath $env:UV_INSTALL_DIR
            Add-SessionPath (Join-Path $env:UV_INSTALL_DIR "bin")
        }
    }

    # Print the error plus hints, then throw a marker the top level recognises.
    function Stop-Install {
        param([string]$Message, [string[]]$Hints)
        Write-Host ""
        Write-Host "Error: $Message" -ForegroundColor Red
        foreach ($h in $Hints) { Write-Host "  $h" }
        throw "YOURSQLFRIEND_INSTALL_FAILED"
    }

    function Show-Success {
        $launcherFound = Test-CommandExists $Package
        Write-Host ""
        Write-Host "============================================" -ForegroundColor Green
        Write-Host "  yourSQLfriend installed successfully!     " -ForegroundColor Green
        Write-Host "============================================" -ForegroundColor Green
        Write-Host ""
        if ($launcherFound) {
            Write-Host "  Type 'yoursqlfriend' to launch the app."
        } else {
            Write-Host "  Close and reopen your terminal so the PATH update takes effect,"
            Write-Host "  then type:" -ForegroundColor Yellow
            Write-Host "    yoursqlfriend" -ForegroundColor White
        }
        Write-Host ""
        Write-Host "  Options:"
        Write-Host "    yoursqlfriend                    # default (port 5000)"
        Write-Host "    yoursqlfriend --port 8080        # custom port"
        Write-Host "    yoursqlfriend --no-browser       # don't auto-open browser"
        Write-Host ""
        Write-Host "  You also need a local LLM running (Ollama or LM Studio)."
        Write-Host "  See: https://github.com/reisset/yourSQLfriend#llm-setup"
        Write-Host ""
    }

    # ------------------------------------------------------------------
    # 1. Existing pipx install? Upgrade it with pipx - don't add a second copy.
    # ------------------------------------------------------------------
    # pipx puts apps in ~\.local\bin; the old installer ran pipx as
    # `python -m pipx`, so pipx.exe itself may not be on PATH - try module forms too.
    Add-SessionPath (Join-Path $HOME ".local\bin")

    $pipx = $null
    $pipxCandidates = @(
        @{ Exe = "pipx";    Pre = @() },
        @{ Exe = "py";      Pre = @("-m", "pipx") },
        @{ Exe = "python";  Pre = @("-m", "pipx") },
        @{ Exe = "python3"; Pre = @("-m", "pipx") }
    )
    foreach ($c in $pipxCandidates) {
        if (-not (Test-CommandExists $c.Exe)) { continue }
        $rc = Invoke-Native -Exe $c.Exe -Arguments ($c.Pre + @("--version")) -Silent
        if ($rc -eq 0) { $pipx = $c; break }
    }

    if ($pipx) {
        $pipxList = Get-NativeOutput -Exe $pipx.Exe -Arguments ($pipx.Pre + @("list"))
        if ($pipxList -match "(?m)^\s*package\s+yoursqlfriend\s") {
            Write-Host "==> Found an existing yourSQLfriend installed with pipx - upgrading it with pipx..." -ForegroundColor Green
            $rc = Invoke-Native -Exe $pipx.Exe -Arguments ($pipx.Pre + @("upgrade", $Package))
            if ($rc -ne 0) {
                Stop-Install "pipx could not upgrade $Package (exit $rc)." @(
                    "Try repairing it:   pipx reinstall $Package",
                    "Or switch to uv:    pipx uninstall $Package   (then re-run this installer)"
                )
            }
            Write-Host "    Note: new installs now use uv (no Python needed); your pipx setup keeps working as before."
            if (-not (Test-CommandExists $Package)) {
                Write-Host "    '$Package' is installed but not on your PATH. Run: pipx ensurepath" -ForegroundColor Yellow
            }
            Show-Success
            return
        }
    }

    # ------------------------------------------------------------------
    # 2. Make sure uv is available (install it if needed).
    # ------------------------------------------------------------------
    Add-UvDirsToPath
    if (Test-CommandExists "uv") {
        $uvVer = (Get-NativeOutput -Exe "uv" -Arguments @("--version")).Trim()
        Write-Host "==> Using $uvVer" -ForegroundColor Green
    } else {
        Write-Host "==> Installing uv (a small tool that installs Python apps - no Python needed)..." -ForegroundColor Green

        # Run Astral's official installer in a separate PowerShell process with
        # ExecutionPolicy Bypass, so (a) it works on locked-down execution policies
        # and (b) anything it does (including `exit`) can't end this script.
        # TLS 1.2 is forced because Windows PowerShell 5.1 may default to older TLS.
        $psExe = $null
        foreach ($name in @("powershell.exe", "pwsh.exe")) {
            $cmd = Get-Command $name -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($cmd) { $psExe = $cmd.Path; break }
        }
        if (-not $psExe) {
            Stop-Install "Could not find powershell.exe to run the uv installer." @(
                "Install uv yourself, then re-run this installer:",
                "  $UvDocsUrl",
                "  (for example: winget install --id=astral-sh.uv -e)"
            )
        }
        $uvCommand = "[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12; irm $UvInstallUrl | iex"
        $rc = Invoke-Native -Exe $psExe -Arguments @("-NoProfile", "-ExecutionPolicy", "ByPass", "-Command", $uvCommand)
        if ($rc -ne 0) {
            Stop-Install "Could not install uv (exit $rc). See the messages above." @(
                "- No internet? Check your connection (or proxy settings) and try again.",
                "- Blocked by your organisation's security policy? Ask IT, or install uv yourself:",
                "    $UvDocsUrl",
                "    (for example: winget install --id=astral-sh.uv -e)",
                "  then re-run this installer."
            )
        }

        Add-UvDirsToPath
        if (-not (Test-CommandExists "uv")) {
            Stop-Install "uv was installed but this script can't find it." @(
                "Close and reopen your terminal, then re-run this installer."
            )
        }
        $uvVer = (Get-NativeOutput -Exe "uv" -Arguments @("--version")).Trim()
        Write-Host "==> Installed $uvVer" -ForegroundColor Green
    }

    if ((Invoke-Native -Exe "uv" -Arguments @("tool", "--help") -Silent) -ne 0) {
        Stop-Install "Your copy of uv is too old (it has no 'uv tool' command)." @(
            "Update it with:  uv self update   (or via the tool you installed it with)",
            "Then re-run this installer."
        )
    }

    # ------------------------------------------------------------------
    # 3. Install yourSQLfriend with uv, or upgrade it if uv already has it.
    # ------------------------------------------------------------------
    $uvList = Get-NativeOutput -Exe "uv" -Arguments @("tool", "list")
    if ($uvList -match "(?m)^yoursqlfriend\s") {
        Write-Host "==> Upgrading $Package..." -ForegroundColor Green
        # --refresh-package: uv caches PyPI's package list for ~10 minutes, so
        # without it an upgrade right after a release says "Nothing to upgrade".
        $rc = Invoke-Native -Exe "uv" -Arguments @("tool", "upgrade", "--refresh-package", $Package, $Package)
        if ($rc -ne 0) {
            Write-Host "    Upgrade failed - reinstalling instead..." -ForegroundColor Yellow
            $rc = Invoke-Native -Exe "uv" -Arguments @("tool", "install", "--force", "--refresh-package", $Package, "--python", $PythonRequest, $Package)
            if ($rc -ne 0) {
                Stop-Install "Could not upgrade $Package (exit $rc). See the messages above." @(
                    "Check your internet connection (or proxy settings) and try again."
                )
            }
        }
    } else {
        Write-Host "==> Installing $Package (uv will fetch Python $PythonRequest if needed)..." -ForegroundColor Green
        $rc = Invoke-Native -Exe "uv" -Arguments @("tool", "install", "--python", $PythonRequest, $Package)
        if ($rc -ne 0) {
            Stop-Install "Could not install $Package (exit $rc). See the messages above." @(
                "- No internet? Check your connection (or proxy settings) and try again.",
                "- 'Executable already exists'? An older copy is in the way. Remove it, or run:",
                "    uv tool install --force --python $PythonRequest $Package"
            )
        }
    }

    # ------------------------------------------------------------------
    # 4. Put uv's tool folder on PATH: permanently (user PATH, for new
    #    terminals) and for this session.
    # ------------------------------------------------------------------
    $rc = Invoke-Native -Exe "uv" -Arguments @("tool", "update-shell") -Silent
    if ($rc -ne 0) {
        Write-Host "    Could not update your PATH automatically. If 'yoursqlfriend' isn't found later, run: uv tool update-shell" -ForegroundColor Yellow
    }
    $toolBin = (Get-NativeOutput -Exe "uv" -Arguments @("tool", "dir", "--bin")).Trim()
    Add-SessionPath $toolBin

    Show-Success
}

# --- Run. Failures are reported without closing the window (see header). ---
$yourSqlFriendInstallFailed = $false
try {
    Install-YourSQLfriend
} catch {
    $yourSqlFriendInstallFailed = $true
    if ("$($_.Exception.Message)" -ne "YOURSQLFRIEND_INSTALL_FAILED") {
        Write-Host ""
        Write-Host "Error: something unexpected went wrong: $($_.Exception.Message)" -ForegroundColor Red
    }
    Write-Host ""
    Write-Host "yourSQLfriend was NOT installed. Fix the problem above and run the installer again." -ForegroundColor Red
    Write-Host "  Help: https://github.com/reisset/yourSQLfriend#-quick-start"
}
# Only set an exit code when run as a script file (.\install.ps1);
# under `irm | iex` an `exit` would close the user's terminal.
if ($yourSqlFriendInstallFailed -and $PSCommandPath) {
    exit 1
}
Remove-Variable -Name yourSqlFriendInstallFailed -ErrorAction SilentlyContinue
Remove-Item -Path Function:\Install-YourSQLfriend -ErrorAction SilentlyContinue
