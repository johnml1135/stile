# Installs stile on the Windows placement: a versioned copy of the package under %LOCALAPPDATA%\stile\app, the launcher in
# %LOCALAPPDATA%\stile\bin (added to the user PATH), your machine file at %APPDATA%\stile\machine.toml, then
# `stile install` for this placement.
#
#   .\install.ps1 -Machine C:\path\to\machine.toml    # first install: your machine file (see examples\machine.example.toml)
#   .\install.ps1                                     # later: keeps the installed machine file
#
# Run it from the Windows clone of this repo. Needs Python 3.13 or later and git on PATH. Run install.sh in WSL for the
# WSL placement; both placements need the same machine file (stile doctor D-X2 compares them).
param([string]$Machine = $env:STILE_MACHINE_FILE)
$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $MyInvocation.MyCommand.Path

# W1 machine file
$dest = Join-Path $env:APPDATA 'stile\machine.toml'
if ($Machine) {
    if (-not (Test-Path -LiteralPath $Machine)) { throw "install.ps1: machine file $Machine does not exist" }
} elseif (-not (Test-Path -LiteralPath $dest)) {
    throw "install.ps1: no machine file. Copy examples\machine.example.toml, edit it, and run: .\install.ps1 -Machine <file>"
}

# Make $link a junction to $target. Replaces an existing link; refuses to replace a real folder.
function Set-Junction([string]$link, [string]$target) {
    $item = Get-Item -LiteralPath $link -Force -ErrorAction SilentlyContinue
    if ($item) {
        if (-not $item.LinkType) { Write-Warning "skip $link (real folder)"; return }
        if (@($item.Target)[0] -eq $target) { return }
        $item.Delete()   # removes only the link
    }
    New-Item -ItemType Junction -Path $link -Target $target | Out-Null
}

function Install-Stile {
    # W2 version
    $sha = ((& git.exe -C $Repo rev-parse --short HEAD) | Out-String).Trim()
    if (-not $sha) { throw "stile: git rev-parse failed in $Repo" }
    & git.exe -C $Repo diff --ignore-cr-at-eol --quiet HEAD -- stile bin; if ($LASTEXITCODE -or (& git.exe -C $Repo ls-files --others --exclude-standard -- stile bin)) { $sha = "$sha-dirty" }

    # W3 app copy: <app>\<sha>\stile (the package) and <app>\<sha>\bin (the launchers, which install reads) and <app>\<sha>\skills
    $root = Join-Path $env:LOCALAPPDATA 'stile'
    $app  = Join-Path $root 'app'
    $copy = Join-Path $app $sha
    & robocopy "$Repo\stile" "$copy\stile" /MIR /XD __pycache__ /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "stile: robocopy of the package failed ($LASTEXITCODE)" }
    & robocopy "$Repo\bin" "$copy\bin" /MIR /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "stile: robocopy of the launchers failed ($LASTEXITCODE)" }
    & robocopy "$Repo\skills" "$copy\skills" /MIR /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "stile: robocopy of the skills failed ($LASTEXITCODE)" }
    $init = "$copy\stile\__init__.py"
    $text = [IO.File]::ReadAllText($init) -replace '(?m)^__version__ = .*$', "__version__ = `"$sha`""
    [IO.File]::WriteAllText($init, $text, (New-Object Text.UTF8Encoding $false))
    (Get-Item -LiteralPath $copy).LastWriteTime = Get-Date
    Set-Junction (Join-Path $app 'current') $copy
    # W4 launchers: copies of the repo's canonical files; `stile install` writes the same bytes
    $bin = Join-Path $root 'bin'
    $gitBash = Join-Path $HOME 'bin'
    [void][IO.Directory]::CreateDirectory($bin)
    [void][IO.Directory]::CreateDirectory($gitBash)
    Copy-Item -LiteralPath "$Repo\bin\stile.cmd" -Destination "$bin\stile.cmd" -Force
    # Git Bash gets native stile.exe and git.exe from `stile install` (Windows cannot run an extensionless script)

    # W5 PATH: the user PATH only, never the machine PATH. Edit the raw registry value so %VAR% entries stay
    # unexpanded and the value kind is kept.
    $literal = '%LOCALAPPDATA%\stile\bin'
    $k = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment', $true)
    try {
        $raw  = [string]$k.GetValue('Path', '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        $kind = try { $k.GetValueKind('Path') } catch { 'ExpandString' }
        $have = @($raw -split ';' | Where-Object { $_ } | ForEach-Object { $_.TrimEnd('\') })
        if (($have -notcontains $literal) -and ($have -notcontains $bin.TrimEnd('\'))) {
            $new = (@($raw -split ';' | Where-Object { $_ }) + $literal) -join ';'
            $k.SetValue('Path', $new, $(if ($new -match '%') { 'ExpandString' } else { $kind }))
            [Environment]::SetEnvironmentVariable('STILE_REFRESH', $null, 'User')   # broadcasts WM_SETTINGCHANGE
            "added $literal to the user PATH"
        }
    } finally { if ($k) { $k.Close() } }

    # W6 machine copy
    if ($Machine) {
        [void][IO.Directory]::CreateDirectory((Split-Path -Parent $dest))
        # LF bytes whatever the checkout's line endings (the WSL copy is LF; doctor D-X2 compares digests)
        $txt = [IO.File]::ReadAllText($Machine).Replace("`r`n", "`n")
        [IO.File]::WriteAllText($dest, $txt, (New-Object Text.UTF8Encoding($false)))
    }

    # W7 install; a failure stops the install, but only after the app copies are tidied
    & "$bin\stile.cmd" install --placement windows --user --json
    $rc = $LASTEXITCODE

    # keep the last 3 app copies (the new one sorts first); a copy in use must not abort the install
    try {
        Get-ChildItem -LiteralPath $app -Directory | Where-Object { -not $_.LinkType } |
            Sort-Object LastWriteTime -Descending | Select-Object -Skip 3 |
            ForEach-Object { Remove-Item -LiteralPath $_.FullName -Recurse -Force; "removed $($_.FullName)" }
    } catch { Write-Warning "stile: could not remove an old app copy: $_" }
    if ($rc) { Write-Warning "stile install failed ($rc)"; exit 1 }
    "stile $sha installed"
}

Install-Stile
