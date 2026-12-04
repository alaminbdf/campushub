# Creates a CampusHub Kanban project + starter issues using GitHub CLI.
# Prereqs: winget install GitHub.cli ; gh auth login ; gh auth refresh -s project
$Owner = "alaminbdf"
$Repo  = "alaminbdf/campushub"
$Title = "CampusHub Kanban"

$labels = @(
  @("module:accounts","1f77b4"), @("module:library","2ca02c"), @("module:lost-found","ff7f0e"),
  @("module:facilities","d62728"), @("module:forecasting","9467bd"), @("module:dashboards","8c564b"),
  @("type:feature","0e8a16"), @("type:test","fbca04"), @("type:docs","c5def5"), @("type:devops","5319e7")
)
foreach ($l in $labels) { gh label create $l[0] --repo $Repo --color $l[1] --force | Out-Null }

$issues = @(
  @("Accounts: verify 9-role RBAC decorator coverage on all views","module:accounts,type:test"),
  @("Accounts: email OTP registration & password reset hardening","module:accounts,type:feature"),
  @("Accounts: audit log & notification regression tests","module:accounts,type:test"),
  @("Library: group reservation consent & invite expiry flow","module:library,type:feature"),
  @("Library: concurrency/row-locking stress test for seat booking","module:library,type:test"),
  @("Library: two-stage no-show release & hold exceptions","module:library,type:feature"),
  @("Library: 3D isometric floorplan UI polish","module:library,type:feature"),
  @("Lost & Found: keyword/category match suggestions","module:lost-found,type:feature"),
  @("Lost & Found: security escalation & handover workflow tests","module:lost-found,type:test"),
  @("Facilities: IT vs Utility queue isolation tests","module:facilities,type:test"),
  @("Facilities: NEEDS_INFO clarification & reopen loop","module:facilities,type:feature"),
  @("Forecasting: RandomForest vs naive baseline evaluation report","module:forecasting,type:feature"),
  @("Dashboards: role KPI workbenches & audited CSV exports","module:dashboards,type:feature"),
  @("DevOps: Render deployment (render.yaml, build.sh, PostgreSQL)","type:devops"),
  @("DevOps: GitHub Actions CI running pytest","type:devops,type:test"),
  @("Docs: finalize README, SRS traceability & contribution journal","type:docs")
)

$proj = gh project create --owner $Owner --title $Title --format json | ConvertFrom-Json
$num  = $proj.number
gh project link $num --owner $Owner --repo $Repo

foreach ($i in $issues) {
  $url = gh issue create --repo $Repo --title $i[0] --label $i[1] --body "Starter task for the CampusHub Kanban board."
  gh project item-add $num --owner $Owner --url $url | Out-Null
  Write-Host "Added: $($i[0])"
}
Write-Host "Done. Open: https://github.com/users/$Owner/projects/$num"
