[CmdletBinding()]
param(
    [switch]$Private
)

# This publisher is deliberately locked to one dedicated folder.
# It refuses to run from Downloads or any parent folder.
$ErrorActionPreference = "Stop"
if ($PSVersionTable.PSVersion.Major -ge 7) {
    $PSNativeCommandUseErrorActionPreference = $false
}

$ProjectRoot = (Resolve-Path -LiteralPath $PSScriptRoot).Path.TrimEnd('\\')
$ExpectedRoot = [System.IO.Path]::GetFullPath((Join-Path $HOME "Documents\\GitHub\\Pi-Power-Thermal-Dashboard")).TrimEnd('\\')

if ($ProjectRoot -ine $ExpectedRoot) {
    throw "Safety stop: this script only runs from '$ExpectedRoot'. Current project folder is '$ProjectRoot'."
}

$RequiredFiles = @(
    "REPO_MARKER.txt",
    "fan_dashboard.py",
    "README.md",
    "requirements.txt",
    ".gitignore",
    "PUBLISH_TO_GITHUB.ps1"
)

foreach ($RequiredFile in $RequiredFiles) {
    $FullPath = Join-Path $ProjectRoot $RequiredFile
    if (-not (Test-Path -LiteralPath $FullPath)) {
        throw "Safety stop: required project file is missing: $RequiredFile"
    }
}

$Marker = (Get-Content -LiteralPath (Join-Path $ProjectRoot "REPO_MARKER.txt") -Raw).Trim()
if ($Marker -ne "pi-power-thermal-dashboard-public-source") {
    throw "Safety stop: project marker does not match this dashboard package."
}

# Do not allow an unexpectedly huge directory to be published.
$SourceBytes = (Get-ChildItem -LiteralPath $ProjectRoot -Recurse -Force -File |
    Where-Object { $_.FullName -notmatch '[\\/]\.git[\\/]' } |
    Measure-Object -Property Length -Sum).Sum
if ($SourceBytes -gt 25MB) {
    throw "Safety stop: project folder is larger than 25 MB. Expected a small source-only project, not a personal data folder."
}

$Repo = "prokyle123/pi-power-thermal-dashboard"
$Description = "Local Raspberry Pi dashboard for PWM fan control, CPU governor modes, UPS telemetry, DS18B20/DHT sensors, and live system health."
$ReleaseTag = "v1.0.0"
$ReleaseAsset = Join-Path $ProjectRoot "Pi-Power-Thermal-Dashboard-v1.0.0.zip"

Write-Host "Project folder verified:" -ForegroundColor Green
Write-Host "  $ProjectRoot" -ForegroundColor Green
Write-Host "GitHub repository:" -ForegroundColor Cyan
Write-Host "  $Repo" -ForegroundColor Cyan

& gh auth status
if ($LASTEXITCODE -ne 0) {
    throw "GitHub CLI is not authenticated. Run 'gh auth login' first, then rerun this script."
}

# Refuse to use a Git repository whose root is above this exact project folder.
$GitTop = & git -C $ProjectRoot rev-parse --show-toplevel 2>$null
if ($LASTEXITCODE -eq 0) {
    $GitTop = (Resolve-Path -LiteralPath $GitTop.Trim()).Path.TrimEnd('\\')
    if ($GitTop -ine $ProjectRoot) {
        throw "Safety stop: Git root is '$GitTop', not the verified project folder."
    }
}

if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot ".git"))) {
    & git -C $ProjectRoot init
    if ($LASTEXITCODE -ne 0) { throw "git init failed." }
}

& git -C $ProjectRoot config user.name "Kyle"
& git -C $ProjectRoot config user.email "50083992+prokyle123@users.noreply.github.com"

& git -C $ProjectRoot add --all
if ($LASTEXITCODE -ne 0) { throw "git add failed." }

$Staged = @(& git -C $ProjectRoot diff --cached --name-only)
if ($LASTEXITCODE -ne 0) { throw "Could not inspect staged files." }
if ($Staged.Count -eq 0) { throw "Safety stop: no project files were staged." }

$Blocked = @($Staged | Where-Object {
    $_ -match '(?i)(^|/)(\.git|downloads|\.git-accidental-backup)(/|$)' -or
    $_ -match '(?i)\.(zip|7z|rar|iso)$'
})
if ($Blocked.Count -gt 0) {
    throw "Safety stop: unexpected staged paths: $($Blocked -join ', ')"
}

Write-Host "Files about to publish:" -ForegroundColor Cyan
$Staged | ForEach-Object { Write-Host "  $_" }

$Confirm = Read-Host "Type PUBLISH to create the GitHub repo and upload only the files listed above"
if ($Confirm -cne "PUBLISH") {
    throw "Publish cancelled. No GitHub repository was created and nothing was pushed."
}

$null = & git -C $ProjectRoot rev-parse --verify HEAD 2>$null
$HasHead = ($LASTEXITCODE -eq 0)
$null = & git -C $ProjectRoot diff --cached --quiet
$HasStagedChanges = ($LASTEXITCODE -ne 0)

if (-not $HasHead -or $HasStagedChanges) {
    $CommitMessage = if ($HasHead) {
        "docs: prepare public project release"
    } else {
        "Initial release: Raspberry Pi Power & Thermal Dashboard"
    }
    & git -C $ProjectRoot commit -m $CommitMessage
    if ($LASTEXITCODE -ne 0) { throw "git commit failed." }
}

& git -C $ProjectRoot branch -M main
if ($LASTEXITCODE -ne 0) { throw "Could not set branch to main." }

$null = & gh repo view $Repo 1>$null 2>$null
$RepoExists = ($LASTEXITCODE -eq 0)

if (-not $RepoExists) {
    $Visibility = if ($Private) { "--private" } else { "--public" }
    Write-Host "Creating GitHub repository..." -ForegroundColor Cyan
    & gh repo create $Repo $Visibility --description $Description --source $ProjectRoot --remote origin --push
    if ($LASTEXITCODE -ne 0) { throw "GitHub repository creation or first push failed." }
} else {
    Write-Host "Repository already exists; pushing the verified project folder..." -ForegroundColor Cyan
    $Remote = "https://github.com/$Repo.git"
    $null = & git -C $ProjectRoot remote get-url origin 2>$null
    if ($LASTEXITCODE -eq 0) {
        & git -C $ProjectRoot remote set-url origin $Remote
    } else {
        & git -C $ProjectRoot remote add origin $Remote
    }
    if ($LASTEXITCODE -ne 0) { throw "Could not configure the GitHub remote." }
    & git -C $ProjectRoot push -u origin main
    if ($LASTEXITCODE -ne 0) { throw "Git push failed." }
}

# Description and topics improve discoverability. A failure here does not affect the code push.
$Topics = "raspberry-pi,raspberry-pi-5,linux-sbc,fan-controller,thermal-management,pwm-fan,ups-monitoring,ds18b20,dht22,system-monitoring,flask,python,home-lab,i2c,cpupower"
& gh repo edit $Repo --description $Description --add-topic $Topics
if ($LASTEXITCODE -ne 0) {
    Write-Warning "The source code is published, but GitHub topics were not set automatically. Add them from the repository Settings page."
}

# Create a version tag and source ZIP for the GitHub Releases page.
$ExistingTag = @(& git -C $ProjectRoot tag -l $ReleaseTag)
if ($ExistingTag -notcontains $ReleaseTag) {
    & git -C $ProjectRoot tag -a $ReleaseTag -m "Raspberry Pi Power & Thermal Dashboard $ReleaseTag"
    if ($LASTEXITCODE -ne 0) { throw "Could not create release tag." }
    & git -C $ProjectRoot push origin $ReleaseTag
    if ($LASTEXITCODE -ne 0) { throw "Could not push release tag." }
}

Remove-Item -LiteralPath $ReleaseAsset -Force -ErrorAction SilentlyContinue
& git -C $ProjectRoot archive --format=zip "--output=$ReleaseAsset" $ReleaseTag
if ($LASTEXITCODE -ne 0) { throw "Could not create release ZIP." }

$null = & gh release view $ReleaseTag --repo $Repo 1>$null 2>$null
if ($LASTEXITCODE -ne 0) {
    & gh release create $ReleaseTag $ReleaseAsset --repo $Repo --title "Raspberry Pi Power & Thermal Dashboard $ReleaseTag" --notes-file (Join-Path $ProjectRoot "docs\\RELEASE_NOTES_v1.0.0.md")
} else {
    & gh release upload $ReleaseTag $ReleaseAsset --repo $Repo --clobber
}
if ($LASTEXITCODE -ne 0) {
    Write-Warning "Source code is published. The release ZIP was not uploaded automatically; rerun this script after checking GitHub CLI output."
}

Write-Host "" 
Write-Host "Published safely:" -ForegroundColor Green
Write-Host "https://github.com/$Repo" -ForegroundColor Green
Start-Process "https://github.com/$Repo"
