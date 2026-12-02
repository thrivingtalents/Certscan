<#
One-time setup so GitHub Actions can deploy CertQR to Firebase on every push to main.

It creates, in the Google Cloud project:
- a service account "github-deployer" that may only build and deploy (Cloud Run source deploys
  and Firebase Hosting), not read secrets or change permissions;
- a Workload Identity pool "github" with a provider that trusts GitHub's sign-in tokens only for
  pushes to the main branch of the given repository. No key file or password is stored anywhere.

Run it once, as a project owner, from the certqr-firebase folder:
    .\tools\setup-github-deploy.ps1 -ProjectId cert-web-a7439 -Repo thrivingtalents/Certscan
Safe to run again. It prints the two values the workflow needs.
#>
param(
    [Parameter(Mandatory = $true)][string]$ProjectId,
    [Parameter(Mandatory = $true)][string]$Repo,
    [string]$Branch = "main"
)

$ErrorActionPreference = "Continue"
if ($env:OS -eq "Windows_NT") {
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
}

function Invoke-Step([string]$Title, [scriptblock]$Command) {
    Write-Host ""
    Write-Host "==> $Title" -ForegroundColor Cyan
    & $Command
    if ($LASTEXITCODE -ne 0) { throw "Step failed: $Title" }
}
function Test-Quiet([scriptblock]$Command) { & $Command *> $null; return ($LASTEXITCODE -eq 0) }

$projectNumber = (gcloud projects describe $ProjectId --format="value(projectNumber)").Trim()
$deployer = "github-deployer@$ProjectId.iam.gserviceaccount.com"
$runtime = "$projectNumber-compute@developer.gserviceaccount.com"
$pool = "github"
$provider = "certscan"

Invoke-Step "Turning on the sign-in services GitHub needs" {
    gcloud services enable iamcredentials.googleapis.com sts.googleapis.com --project $ProjectId
}

if (-not (Test-Quiet { gcloud iam service-accounts describe $deployer --project $ProjectId })) {
    Invoke-Step "Creating the deploy account $deployer" {
        gcloud iam service-accounts create github-deployer --project $ProjectId `
            --display-name "GitHub Actions: deploy CertQR" `
            --description "Used by GitHub Actions in $Repo to deploy Cloud Run and Firebase Hosting"
    }
}

# what the deploy account may do: build from source and deploy Cloud Run, deploy Hosting
foreach ($role in @("roles/run.sourceDeveloper", "roles/firebasehosting.admin", "roles/serviceusage.serviceUsageConsumer")) {
    Invoke-Step "Allowing the deploy account: $role" {
        gcloud projects add-iam-policy-binding $ProjectId --member "serviceAccount:$deployer" --role $role --condition=None --quiet *> $null
    }
}
# the app (and its build) run as the default compute account; deploying needs permission to use it
Invoke-Step "Allowing the deploy account to deploy as the app's runtime account" {
    gcloud iam service-accounts add-iam-policy-binding $runtime --project $ProjectId `
        --member "serviceAccount:$deployer" --role roles/iam.serviceAccountUser --quiet *> $null
}

if (-not (Test-Quiet { gcloud iam workload-identity-pools describe $pool --location global --project $ProjectId })) {
    Invoke-Step "Creating the Workload Identity pool '$pool'" {
        gcloud iam workload-identity-pools create $pool --location global --project $ProjectId --display-name "GitHub"
    }
}

$condition = "assertion.repository == '$Repo' && assertion.ref == 'refs/heads/$Branch'"
if (-not (Test-Quiet { gcloud iam workload-identity-pools providers describe $provider --workload-identity-pool $pool --location global --project $ProjectId })) {
    Invoke-Step "Trusting GitHub sign-ins from $Repo ($Branch only)" {
        gcloud iam workload-identity-pools providers create-oidc $provider --workload-identity-pool $pool `
            --location global --project $ProjectId --display-name "GitHub $Repo" `
            --issuer-uri "https://token.actions.githubusercontent.com" `
            --attribute-mapping "google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref" `
            --attribute-condition $condition
    }
} else {
    Invoke-Step "Updating which GitHub sign-ins are trusted ($Repo, $Branch only)" {
        gcloud iam workload-identity-pools providers update-oidc $provider --workload-identity-pool $pool `
            --location global --project $ProjectId --attribute-condition $condition
    }
}

$principal = "principalSet://iam.googleapis.com/projects/$projectNumber/locations/global/workloadIdentityPools/$pool/attribute.repository/$Repo"
Invoke-Step "Letting $Repo act as the deploy account" {
    gcloud iam service-accounts add-iam-policy-binding $deployer --project $ProjectId `
        --member $principal --role roles/iam.workloadIdentityUser --quiet *> $null
}

Write-Host ""
Write-Host "Done. Values for .github/workflows/deploy-firebase.yml:" -ForegroundColor Green
Write-Host "  workload_identity_provider: projects/$projectNumber/locations/global/workloadIdentityPools/$pool/providers/$provider"
Write-Host "  service_account:            $deployer"
