# Hosting CertQR on Firebase

This folder is a copy of CertQR set up to run on Firebase instead of Render.

CertQR is a Python (Flask) server with a database, and Firebase Hosting on its own only serves fixed files. So it runs in two parts:

| Part | What it does |
|---|---|
| **Firebase Hosting** | Your public address (`https://<project>.web.app` or your own domain). Serves the CSS, fonts and logo from Firebase's CDN and passes every other request to the app. |
| **Cloud Run** (`certqr`, Singapore) | Runs the app itself: admin panel, registration, PDF making and the email worker. |
| **Cloud Storage** (`<project>-certqr-data`) | Keeps certificate designs, issued PDFs, fonts and email pictures, plus a live backup of the database. |
| **Secret Manager** | Holds `SECRET_KEY` and the admin password. |

The database is SQLite on the server's own disk. [Litestream](https://litestream.io) copies every change to Cloud Storage within about a second and restores it whenever the server starts, so nothing is lost when Cloud Run stops the server.

## What you need (one time)

1. A Firebase project on the **Blaze (pay as you go)** plan. Cloud Run needs billing turned on. Create it at https://console.firebase.google.com.
2. The Google Cloud CLI: https://cloud.google.com/sdk/docs/install. Then run `gcloud auth login`.
3. Node.js (for the Firebase CLI, run through `npx`). Then run `npx firebase-tools login`.
4. Python (already used for this app) to build the Hosting folder.

## Deploy

From this folder, in PowerShell:

```powershell
.\deploy-firebase.ps1 -ProjectId your-firebase-project-id
```

The first run asks you to choose the admin password, creates the bucket and secrets, builds the app on Google Cloud (no Docker needed on your computer) and publishes Hosting. Run the same command again to ship updates; it only creates what is missing.

Options:

| Option | Default | Notes |
|---|---|---|
| `-MinInstances` | keep current (`0` at first) | `0`: the server sleeps when idle (cheapest; the first visit after a quiet spell takes a few seconds). Use `1` on event days so it is always awake, then redeploy with `0`. |
| `-BaseUrl` | keep current (`https://<ProjectId>.web.app` at first) | Set it once you add a custom domain in Firebase Hosting, **before printing QR codes**. Also set it if your Firebase site name differs from the project ID. |
| `-SkipSetup` | off | Only build and deploy; skip the bucket, secrets and permissions. GitHub Actions uses this. |
| `-Region` / `-Service` | `asia-southeast1` / `certqr` | If you change them, change `firebase.json` to match. |

Then open `https://<project>.web.app/admin` and set up email under **Email setup**, as on Render.

## Automatic deploys from GitHub

Every push to `main` that changes something in `certqr-firebase/` deploys the site by itself through GitHub Actions ([.github/workflows/deploy-firebase.yml](../.github/workflows/deploy-firebase.yml)). The app at the top of the repository still goes to Render, as before.

What happens on each push:
1. The app's tests run. If any fail, nothing is deployed and the live site keeps running the previous version.
2. Firebase Hosting (the stylesheet, scripts, fonts and logo) is uploaded first, then the app is built and deployed to Cloud Run, the same as running the script by hand. It takes about 3–7 minutes. This order means new pages never go live before the files they link to. For the few minutes the app takes to build, the previous pages may already show the new stylesheet. On the very first deploy the order is reversed, because Hosting needs the Cloud Run service to exist.

To see whether it worked, open the repository on GitHub → **Actions** → **Deploy CertQR to Firebase**. A green tick means it's live; a red cross means it stopped, and the live site wasn't changed. To deploy again without a code change, open that page and click **Run workflow**.

Automatic deploys keep the current settings: the always-awake setting (`-MinInstances`) and your own address (`-BaseUrl`). Change those by running the script by hand, as above.

How GitHub signs in: Google Cloud trusts GitHub's sign-in token through Workload Identity Federation, only for pushes to `main` of `thrivingtalents/Certscan`, so no password or key is stored in GitHub. GitHub acts as a deploy-only account, `github-deployer`, which can build and deploy but can't read the app's secrets or change permissions. This was set up once with `tools/setup-github-deploy.ps1`; run it again if the repository is renamed or moved.

## What changed from the Render version

- `config.py`: the login cookie is named `__session`. Firebase Hosting removes every other cookie before a request reaches the app, so without this, admin logins and forms would fail. `DB_PATH` lets the database live apart from the other files. `BASE_URL` defaults to `https://<FIREBASE_PROJECT>.web.app`.
- `db.py`, `mailer.py`: use `DB_PATH` when it is set.
- `app.py`: the "refuse to start without `SECRET_KEY` and a real admin password" check also runs on Cloud Run.
- New: `Dockerfile`, `start.sh`, `litestream.yml`, `firebase.json`, `tools/build_public.py`, `deploy-firebase.ps1`.
- `render.yaml` was left out.

## Limits to know

- **One server at a time** (`max-instances 1`). SQLite and its backup need a single writer. One server easily handles a hall of a few hundred people; this is the same as the Render setup.
- **60-second limit through Firebase Hosting.** Requests passed from Hosting to Cloud Run are cut off after 60 seconds. "Download everyone" for a very large session could hit this; download in smaller ticked batches if it does.
- **Redeploying during a live event**: for a few seconds the old and new servers overlap, and a registration made in that moment could miss the backup. Deploy before or after events, not during.
- **Cost**: with `-MinInstances 0` you mostly pay for the minutes the server is awake (it stays awake about 15 minutes after the last visit), plus a few cents of storage. With `-MinInstances 1` it runs all the time, roughly USD 40-60 a month, so only use it on event days.
- `/healthz` returns Google's own 404 page on Cloud Run, because Google reserves that path. Nothing needs it here: Cloud Run checks the app's port itself.
- If your Google Cloud organisation blocks public Cloud Run services ("allUsers"), the deploy step will fail; an organisation admin has to allow it for this project.

## Moving existing data from Render (optional)

1. On Render, download `/var/data/certqr.db` and the `templates`, `certs`, `fonts` and `email-pictures` folders (Render Shell or a disk snapshot).
2. Upload the folders to the bucket: `gcloud storage cp -r templates certs fonts email-pictures gs://<project>-certqr-data/`.
3. Load the database into the Litestream backup from your computer (needs the `litestream` tool): `litestream replicate -exec "cmd /c exit" certqr.db gcs://<project>-certqr-data/litestream/certqr.db`, or ask for help with this step.
4. Redeploy. Keep the **same `SECRET_KEY`** as on Render if you want the saved mail password to keep working; otherwise enter it again under Email setup.
