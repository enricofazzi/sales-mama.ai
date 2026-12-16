# Telegram companion publisher (Windows): run every 10 minutes from Task Scheduler on a
# DEDICATED read-only clone. Pulls fast-forward only, then writes per-rep snapshots outside the repo,
# and only when the checkout is clean and exactly at its upstream (stale data is never labelled fresh).
# Snapshot folder: $env:MAMA_TELEGRAM_SNAPSHOTS (set the SAME folder for the bot), else the config default.
# Usage: publish.ps1 [-Names]     (-Names only after the manager/DPO agree, ADR-0011)
param([switch]$Names)
$ErrorActionPreference = "Continue"
Set-Location (Join-Path $PSScriptRoot "..\..")
if ($env:MAMA_TELEGRAM_SNAPSHOTS) { $out = $env:MAMA_TELEGRAM_SNAPSHOTS }
else {
  $cfg = if ($env:MAMA_CONFIG_DIR) { $env:MAMA_CONFIG_DIR } else { Join-Path $HOME ".config\sales-mama" }
  $out = Join-Path $cfg "telegram\snapshots"
}
git pull --ff-only --quiet
if ($LASTEXITCODE -ne 0) { Write-Output "pull failed: snapshots not refreshed (the bot says data is unavailable after 15 min)"; exit 1 }
$pyArgs = @("scripts/rep_digest.py", "--all", "--require-clean-upstream", "--out", $out)
if ($Names) { $pyArgs += "--names" }
python @pyArgs
if (-not $?) { Write-Output "python did not run: snapshots not refreshed"; exit 1 }
exit $LASTEXITCODE
