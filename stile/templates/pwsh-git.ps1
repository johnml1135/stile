function git {
    # stile: the same fast path as the sh shim. Only the subcommands below start Python.
    # PowerShell drops the first bare `--` from $args. Put it back from the call's own syntax tree, so that
    # `git checkout -- f` reaches git as typed. (The tree is the call as written: when it cannot be matched to
    # $args, for example after a splat, $args is used as it is.)
    $a = @($args)
    try {
        $ast = [System.Management.Automation.Language.Parser]::ParseInput($MyInvocation.Statement, [ref]$null, [ref]$null)
        $cmd = $ast.Find({ param($n) $n -is [System.Management.Automation.Language.CommandAst] }, $false)
        if ($cmd) {
            $els = @($cmd.CommandElements)
            $i = 1
            while ($i -lt $els.Count -and -not ($els[$i] -is [System.Management.Automation.Language.CommandParameterAst] -and $els[$i].Extent.Text -ceq '--')) { $i++ }
            if ($i -lt $els.Count -and $els.Count - 2 -eq $a.Count) {
                $l = [System.Collections.Generic.List[object]]::new($a)
                $l.Insert($i - 1, '--')
                $a = $l.ToArray()
            }
        }
    } catch { }
    $sub = $null; $skip = $false
    foreach ($x in $a) {
        if ($skip) { $skip = $false; continue }
        $t = "$x"
        if (@('-C', '-c', '--git-dir', '--work-tree', '--namespace', '--exec-path', '--config-env', '--super-prefix') -ccontains $t) { $skip = $true; continue }
        if ($t.StartsWith('-')) { continue }
        $sub = $t; break
    }
    if (@(@@SUBS@@) -ccontains $sub) {
        if (-not (Test-Path -LiteralPath (Join-Path @@APP@@ 'stile/__init__.py'))) {
            [Console]::Error.WriteLine('stile: the app copy is missing, so this git call ran unguarded')
            & @@GIT@@ @a
            return
        }
        $stub = @@STUB@@
        & @@PY@@ -c $stub guard shim --real @@GIT@@ -- @a
    } else {
        & @@GIT@@ @a
    }
}
