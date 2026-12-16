# Sales Mama nightly run (Windows). Scheduled by `mama-setup --runner` with schtasks.
# Runner-safe (scripts/runner_policy.py): it runs as `nightly-bot` (role rep, not the
# manager), writes only wiki/ raw/ log/, runs only the listed scripts and shares work only
# through scripts/sync.py. It refuses to start when `runner_policy.py --check` fails.
# Usage: nightly.ps1 ["/mama-nightly dry-run"]   (default prompt: /mama-nightly)
param([string]$Prompt = "/mama-nightly")
$ErrorActionPreference = "Continue"
Set-Location (Join-Path $PSScriptRoot "..")
New-Item -ItemType Directory -Force -Path "runner\logs" | Out-Null
$ts = Get-Date -Format "yyyyMMdd-HHmm"
$suffix = if ($Prompt -like "*dry-run*") { "-dry-run" } else { "" }
$lock = "runner\logs\.lock"
if (Test-Path $lock) {
  Add-Content "runner\logs\runs.log" "$ts skipped: another run holds $lock"
  exit 1
}
New-Item -ItemType Directory -Path $lock | Out-Null
# Identity nightly-bot: scripts and the write guard read MAMA_RUNNER; send.py and connect.py refuse (ADR-0007).
$env:MAMA_RUNNER = "1"
$env:GIT_AUTHOR_NAME = "Sales Mama nightly-bot"; $env:GIT_AUTHOR_EMAIL = "nightly-bot@sales-mama.invalid"
$env:GIT_COMMITTER_NAME = $env:GIT_AUTHOR_NAME; $env:GIT_COMMITTER_EMAIL = $env:GIT_AUTHOR_EMAIL
$code = 1
try {
  # The first Python 3.10+ that really runs (python3 is often the Microsoft Store stub).
  $py = $null
  foreach ($c in @(@("python3"), @("python"), @("py", "-3"))) {
    $exe = $c[0]; $pre = @($c | Select-Object -Skip 1)
    if (Get-Command $exe -ErrorAction SilentlyContinue) {
      & $exe @pre -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" *> $null
      if ($LASTEXITCODE -eq 0) { $py = $c; break }
    }
  }
  if (-not $py) {
    Add-Content "runner\logs\runs.log" "$ts refused: no working Python 3.10+ (run python scripts/doctor.py --preflight)"
    exit 1
  }
  $exe = $py[0]; $pre = @($py | Select-Object -Skip 1)
  $check = & $exe @pre scripts/runner_policy.py --check 2>&1
  if ($LASTEXITCODE -ne 0) {
    Add-Content "runner\logs\runs.log" "$ts refused: not runner-safe"
    Add-Content "runner\logs\runs.log" ($check -join "`n")
    exit 1
  }
  $allowed = (& $exe @pre scripts/runner_policy.py --allowed | Out-String).Trim()
  $denied = (& $exe @pre scripts/runner_policy.py --disallowed | Out-String).Trim()
  claude -p $Prompt `
    --setting-sources project `
    --permission-mode dontAsk `
    --permission-prompts none `
    --allowedTools $allowed `
    --disallowedTools $denied `
    --output-format json *> "runner\logs\$ts$suffix.json"
  $code = $LASTEXITCODE
  Add-Content "runner\logs\runs.log" "$ts prompt=`"$Prompt`" exit=$code log=runner\logs\$ts$suffix.json"
} finally {
  Remove-Item $lock -Force
}
exit $code

# Codex: not runner-safe (no write-guard hook, and workspace-write lets it change scripts/).
# Do not schedule Codex as the nightly runner.
