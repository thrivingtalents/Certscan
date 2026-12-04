<#
Deploys CertQR to Firebase: the Python app runs on Cloud Run, and Firebase Hosting sends every
request to it (static files are served by Firebase's CDN).

Run it from this folder:
    .\deploy-firebase.ps1 -ProjectId my-firebase-project

Safe to run again for every update. See DEPLOY-FIREBASE.md for the one-time setup.
GitHub Actions runs it with -SkipSetup on every push to main (.github/workflows/deploy-firebase.yml).
#>
param(
    [Parameter(Mandatory = $true)][string]$ProjectId,
    [string]$Region = "asia-southeast1",
    [string]$Service = "certqr",
    # 0 = the server sleeps when nobody uses it (cheapest; the first visit after a quiet spell takes a few seconds).
    # 1 = always awake, for live events. Leave it out to keep whatever the server has now.
    [ValidateRange(-1, 1)][int]$MinInstances = -1,
    # Your own address, e.g. https://cert.example.com. Leave it out to keep the current one
    # (https://<ProjectId>.web.app on the first deploy). Set it before printing QR codes.
    [string]$BaseUrl = "",
    # Only build and deploy: skip creating the bucket, secrets and permissions. Used by GitHub Actions,
    # whose deploy account isn't allowed to change those.
    [switch]$SkipSetup,
    [string]$AppName = "CertQR",
    [string]$DisplayTz = "Asia/Kuala_Lumpur"
)

$ErrorActionPreference = "Continue"
Set-Location -Path $PSScriptRoot
if ($env:OS -eq "Windows_NT") {
    # pick up tools installed since this window was opened (e.g. the Google Cloud CLI)
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
}
$Bucket = "$ProjectId-certqr-data"

function Invoke-Step([string]$Title, [scriptblock]$Command) {
    Write-Host ""
    Write-Host "==> $Title" -ForegroundColor Cyan
    & $Command
    if ($LASTEXITCODE -ne 0) { throw "Step failed: $Title" }
}

function Test-Quiet([scriptblock]$Command) {
    & $Command *> $null
    return ($LASTEXITCODE -eq 0)
}

function New-SecretFromText([string]$Name, [string]$Value) {
    # written without a trailing newline, which would otherwise become part of the secret
    $tmp = [System.IO.Path]::GetTempFileName()
    try {
        [System.IO.File]::WriteAllText($tmp, $Value, (New-Object System.Text.UTF8Encoding($false)))
        gcloud secrets create $Name --project $ProjectId --replication-policy=automatic --data-file="$tmp"
        if ($LASTEXITCODE -ne 0) { throw "Could not create secret $Name" }
    } finally {
        Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
    }
}

# ---------------------------------------------------------------- checks
foreach ($tool in @("gcloud", "npx", "python")) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "'$tool' is not installed or not on PATH. See DEPLOY-FIREBASE.md."
    }
}
$fb = Get-Content -Raw firebase.json | ConvertFrom-Json
$run = $fb.hosting.rewrites[0].run
if ($run.serviceId -ne $Service -or $run.region -ne $Region) {
    throw "firebase.json points at service '$($run.serviceId)' in '$($run.region)'. Edit it to '$Service' / '$Region' or pass matching -Service / -Region."
}

# ---------------------------------------------------------------- Google Cloud setup (only does what's missing)
if (-not $SkipSetup) {
Invoke-Step "Turning on the Google Cloud services CertQR needs" {
    gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com `
        secretmanager.googleapis.com storage.googleapis.com firebasehosting.googleapis.com --project $ProjectId
}

if (-not (Test-Quiet { gcloud storage buckets describe "gs://$Bucket" --project $ProjectId })) {
    Invoke-Step "Creating storage bucket gs://$Bucket (designs, certificates, database backup)" {
        gcloud storage buckets create "gs://$Bucket" --project $ProjectId --location $Region --uniform-bucket-level-access
    }
}

if (-not (Test-Quiet { gcloud secrets describe certqr-secret-key --project $ProjectId })) {
    Write-Host ""
    Write-Host "==> Creating SECRET_KEY (keep it: it also encrypts the saved mail password)" -ForegroundColor Cyan
    $bytes = New-Object byte[] 32
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    New-SecretFromText "certqr-secret-key" (($bytes | ForEach-Object { $_.ToString("x2") }) -join "")
}

if (-not (Test-Quiet { gcloud secrets describe certqr-admin-password --project $ProjectId })) {
    Write-Host ""
    Write-Host "==> Choose the admin login password" -ForegroundColor Cyan
    $secure = Read-Host "Admin password" -AsSecureString
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
    if ([string]::IsNullOrWhiteSpace($plain) -or $plain -eq "change-me") { throw "Pick a real admin password." }
    New-SecretFromText "certqr-admin-password" $plain
    $plain = $null
}

$projectNumber = (gcloud projects describe $ProjectId --format="value(projectNumber)").Trim()
$runAccount = "serviceAccount:$projectNumber-compute@developer.gserviceaccount.com"

Invoke-Step "Letting the app read and write its bucket" {
    gcloud storage buckets add-iam-policy-binding "gs://$Bucket" --member=$runAccount --role=roles/storage.objectAdmin --project $ProjectId --quiet *> $null
}
foreach ($secret in @("certqr-secret-key", "certqr-admin-password")) {
    Invoke-Step "Letting the app read secret $secret" {
        gcloud secrets add-iam-policy-binding $secret --member=$runAccount --role=roles/secretmanager.secretAccessor --project $ProjectId --quiet *> $null
    }
}
}

# ---------------------------------------------------------------- order of the two parts
# The app's pages link to its stylesheet and scripts by a stamp of their contents (asset() in app.py).
# Uploading those files to Firebase Hosting first means the new pages never go live before the files
# they link to: otherwise, for the 2-3 minutes the app takes to build, new pages showed without their
# new look. Hosting forwards requests to the Cloud Run service, so on the very first deploy (no service
# yet) Hosting has to come after the app.
function Publish-Hosting {
    Invoke-Step "Building the Firebase Hosting folder" { python tools/build_public.py }
    Invoke-Step "Deploying Firebase Hosting (stylesheet, scripts, fonts, logo)" {
        npx --yes firebase-tools@latest deploy --only hosting --project $ProjectId
    }
}
$serviceExists = Test-Quiet { gcloud run services describe $Service --project $ProjectId --region $Region --format="value(metadata.name)" }
if ($serviceExists) { Publish-Hosting }

# ---------------------------------------------------------------- app on Cloud Run
# --update-env-vars keeps settings that aren't listed here, such as a BASE_URL set by an earlier deploy
$envVars = "DATA_DIR=/var/data,DB_PATH=/var/lib/certqr/certqr.db,LITESTREAM_BUCKET=$Bucket,FIREBASE_PROJECT=$ProjectId,APP_NAME=$AppName,DISPLAY_TZ=$DisplayTz"
if ($BaseUrl) { $envVars += ",BASE_URL=$($BaseUrl.TrimEnd('/'))" }
$extra = @()
if ($MinInstances -ge 0) { $extra += "--min-instances=$MinInstances" }
# making the service public changes its permissions, which only the one-time setup is allowed to do
if (-not $SkipSetup) { $extra += "--allow-unauthenticated" }

# max-instances 1: SQLite and its Litestream backup must have a single writer.
# no-cpu-throttling: the email/certificate worker keeps running after a page has been answered.
Invoke-Step "Building and deploying the app to Cloud Run (takes 3-6 minutes)" {
    gcloud run deploy $Service --source . --project $ProjectId --region $Region `
        --execution-environment gen2 --no-cpu-throttling --cpu-boost --cpu 1 --memory 1Gi `
        --max-instances 1 --concurrency 40 --timeout 300 `
        --clear-volumes --clear-volume-mounts `
        --add-volume "name=data,type=cloud-storage,bucket=$Bucket" `
        --add-volume-mount "volume=data,mount-path=/var/data" `
        --update-env-vars $envVars `
        --set-secrets "SECRET_KEY=certqr-secret-key:latest,ADMIN_PASSWORD=certqr-admin-password:latest" `
        @extra --quiet
}

# ---------------------------------------------------------------- Firebase Hosting, on the first deploy
if (-not $serviceExists) { Publish-Hosting }

$site = if ($BaseUrl) { $BaseUrl.TrimEnd('/') } else {
    $svc = (gcloud run services describe $Service --project $ProjectId --region $Region --format=json 2>$null) -join "`n" | ConvertFrom-Json
    $current = ($svc.spec.template.spec.containers[0].env | Where-Object { $_.name -eq "BASE_URL" }).value
    if ($current) { $current.TrimEnd('/') } else { "https://$ProjectId.web.app" }
}
Write-Host ""
Write-Host "Done. Admin panel: $site/admin" -ForegroundColor Green
# (/healthz isn't reachable on Cloud Run: Google reserves that path. Cloud Run checks the port itself.)
