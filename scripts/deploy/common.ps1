Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-AzdEnv {
    $values = @{}
    foreach ($line in (azd env get-values)) {
        if ($line -match '^([A-Za-z0-9_]+)="?(.*?)"?$') { $values[$Matches[1]] = $Matches[2] }
    }
    $values
}

function Set-AzdEnv([string]$Name, [string]$Value) {
    azd env set $Name $Value | Out-Null
    if ($LASTEXITCODE) { throw "azd env set $Name failed" }
}

function Invoke-Az {
    $output = & az @args
    if ($LASTEXITCODE) { throw "az $($args -join ' ') failed" }
    $output
}

function Get-RepoRoot { (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path }

function Invoke-GraphPatch([string]$Uri, $Body) {
    $file = Join-Path ([IO.Path]::GetTempPath()) ([IO.Path]::GetRandomFileName())
    try {
        $Body | ConvertTo-Json -Depth 20 | Set-Content -Path $file -Encoding utf8
        Invoke-Az rest --method PATCH --uri $Uri --headers 'Content-Type=application/json' --body "@$file" | Out-Null
    }
    finally { Remove-Item $file -ErrorAction SilentlyContinue }
}
