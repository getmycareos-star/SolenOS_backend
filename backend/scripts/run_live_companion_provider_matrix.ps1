[CmdletBinding()]
param(
    [string[]]$Providers = @("qwen", "openai", "anthropic")
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location $repoRoot

if (-not $env:DATABASE_URL -or $env:DATABASE_URL -notmatch '^postgres(?:ql)?(?:\+[^:]+)?://') {
    throw "DATABASE_URL must point to an isolated, migrated PostgreSQL database. SQLite is not accepted."
}

$allowed = @("qwen", "openai", "anthropic")
foreach ($provider in $Providers) {
    if ($provider -notin $allowed) {
        throw "Unsupported provider '$provider'. Allowed: $($allowed -join ', ')."
    }
}

$previousProvider = $env:SOLENOS_CONVERSATION_PROVIDER
$previousEval = $env:SOLENOS_RUN_LIVE_COMPANION_PROVIDER_EVAL
try {
    $env:SOLENOS_RUN_LIVE_COMPANION_PROVIDER_EVAL = "1"
    foreach ($provider in $Providers) {
        Write-Host ""
        Write-Host "=== Live Companion acceptance: $provider ===" -ForegroundColor Cyan
        $env:SOLENOS_CONVERSATION_PROVIDER = $provider
        & python -m pytest backend/live_tests/test_companion_provider_acceptance.py -q -s
        if ($LASTEXITCODE -ne 0) {
            throw "Live Companion acceptance failed for provider '$provider' (exit $LASTEXITCODE)."
        }
        Write-Host "PASS: $provider completed the live acceptance suite." -ForegroundColor Green
    }
}
finally {
    if ($null -eq $previousProvider) {
        Remove-Item Env:SOLENOS_CONVERSATION_PROVIDER -ErrorAction SilentlyContinue
    } else {
        $env:SOLENOS_CONVERSATION_PROVIDER = $previousProvider
    }
    if ($null -eq $previousEval) {
        Remove-Item Env:SOLENOS_RUN_LIVE_COMPANION_PROVIDER_EVAL -ErrorAction SilentlyContinue
    } else {
        $env:SOLENOS_RUN_LIVE_COMPANION_PROVIDER_EVAL = $previousEval
    }
}
