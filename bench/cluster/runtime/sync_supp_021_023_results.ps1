param(
    [Parameter(Mandatory=$true)]
    [ValidateSet("supp-osdi-021-orthogonal-ablation", "supp-osdi-022-practitioner-baselines", "supp-osdi-023-posix-and-preempt")]
    [string]$Experiment
)

$ErrorActionPreference = "Stop"
$remoteBase = "/srv/ax-cluster/runs/supplements/$Experiment"
$localResults = "d:\code\ax-multi-agent-experiments\results\$Experiment"
$paperData = "C:\Users\HXY\Documents\Codex\2026-10-22\https-www-usenix-org-conferences-author\work\osdi2027\data\$Experiment"

New-Item -ItemType Directory -Force -Path $localResults | Out-Null
New-Item -ItemType Directory -Force -Path $paperData | Out-Null

# Pull structured summary.json and REPORT.md to both workspace results/ and paper data/ (strict isolation)
scp "idcai-60001:$remoteBase/summary.json" "idcai-60001:$remoteBase/REPORT.md" "$localResults\"
if ($LASTEXITCODE -ne 0) { throw "Failed to fetch summary.json / REPORT.md for $Experiment" }

Copy-Item -Force "$localResults\summary.json" "$paperData\summary.json"
Copy-Item -Force "$localResults\REPORT.md" "$paperData\REPORT.md"

Write-Host "[OK] Synced $Experiment ->"
Write-Host "  - $localResults\summary.json"
Write-Host "  - $localResults\REPORT.md"
Write-Host "  - $paperData\summary.json"
Write-Host "  - $paperData\REPORT.md"
