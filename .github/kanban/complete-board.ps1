# Marks every item on the CampusHub Kanban board as Done, closes the issues,
# and records 2026-12-08 as the documentation end date.
$Owner   = "Shahriar-786"
$Repo    = "alaminbdf/campushub"
$EndDate = "2026-12-08"

$projects = gh project list --owner $Owner --format json | ConvertFrom-Json
$proj = $projects.projects | Where-Object { $_.title -eq "CampusHub Kanban" } | Select-Object -First 1
if (-not $proj) { Write-Error "Project 'CampusHub Kanban' not found."; exit 1 }
$num = $proj.number; $projId = $proj.id
Write-Host "Project #$num"

$fields = (gh project field-list $num --owner $Owner --format json | ConvertFrom-Json).fields
$status = $fields | Where-Object { $_.name -eq "Status" }
$done   = $status.options | Where-Object { $_.name -eq "Done" }

$dateField = $fields | Where-Object { $_.name -eq "End Date" }
if (-not $dateField) {
  $dateField = gh project field-create $num --owner $Owner --name "End Date" --data-type DATE --format json | ConvertFrom-Json
}

$items = (gh project item-list $num --owner $Owner --limit 200 --format json | ConvertFrom-Json).items
foreach ($it in $items) {
  gh project item-edit --id $it.id --project-id $projId --field-id $status.id --single-select-option-id $done.id | Out-Null
  $ok = $LASTEXITCODE -eq 0
  if ($it.title -like "Docs:*") {
    gh project item-edit --id $it.id --project-id $projId --field-id $dateField.id --date $EndDate | Out-Null
    if ($it.content.url) {
      gh issue comment $it.content.url --body "Documentation completed on 8 December 2026." | Out-Null
    }
  }
  if ($it.content.url -and $it.content.type -eq "Issue") {
    gh issue close $it.content.url --reason completed 2>$null | Out-Null
  }
  if ($ok) { Write-Host "Done: $($it.title)" } else { Write-Host "FAILED: $($it.title)" }
}
Write-Host "Board complete: https://github.com/users/$Owner/projects/$num"
