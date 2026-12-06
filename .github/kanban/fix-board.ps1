# Creates the Kanban project under YOUR account and adds the repo's existing open issues.
$Owner = "Shahriar-786"
$Repo  = "alaminbdf/campushub"
$Title = "CampusHub Kanban"

$proj = gh project create --owner $Owner --title $Title --format json | ConvertFrom-Json
if (-not $proj.number) { Write-Error "Project creation failed."; exit 1 }
$num = $proj.number
Write-Host "Created project #$num"

gh project link $num --owner $Owner --repo $Repo 2>$null

$issues = gh issue list --repo $Repo --state open --limit 100 --json url,title | ConvertFrom-Json
foreach ($i in $issues) {
  gh project item-add $num --owner $Owner --url $i.url | Out-Null
  if ($LASTEXITCODE -eq 0) { Write-Host "Added: $($i.title)" } else { Write-Host "FAILED: $($i.title)" }
}
Write-Host "Done. Open: https://github.com/users/$Owner/projects/$num"
