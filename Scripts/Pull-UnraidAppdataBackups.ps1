# Copies Unraid's nightly appdata backups to F:\NAS Backups and keeps 14 days.
# Installed by scheduled task "Pull Unraid Appdata Backups" (daily 05:00, runs as the logged-on user).
$src  = '\\UNRAIDNAS\ComputerSyncs\Unraid Appdata Backups'
$dest = 'F:\NAS Backups\Unraid Appdata Archives'
$log  = Join-Path $dest 'pull.log'
New-Item -ItemType Directory -Force $dest | Out-Null
robocopy $src $dest /E /XO /R:3 /W:30 /NP /NDL /LOG+:$log | Out-Null
$rc = $LASTEXITCODE
Get-ChildItem $dest -Directory | Where-Object { $_.Name -match '^\d{4}-\d{2}-\d{2}$' -and $_.LastWriteTime -lt (Get-Date).AddDays(-14) } |
  Remove-Item -Recurse -Force
Add-Content $log "$(Get-Date -f 'yyyy-MM-dd HH:mm:ss') robocopy exit $rc"
exit ([int]($rc -ge 8))
