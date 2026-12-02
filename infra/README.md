# SkyCheck infrastructure (Google Cloud)

Everything is a script. Nothing is created by clicking in the console. **A human approves the first
run of `bootstrap.sh`, every deploy, and anything that costs money or makes a service public.**
Every script has `--dry-run`, which prints the exact commands and runs none of them.

```
Firebase Hosting (apps/web/dist) --/api/**--> Cloud Run skycheck-api   (public)
Cloud Scheduler skycheck-cycle   */5 --OIDC--> Cloud Run skycheck-worker (private) POST /internal/cycle
Cloud Scheduler skycheck-recorder */10 -OAuth-> Cloud Run Admin API jobs:run -> Cloud Run job skycheck-recorder
One image (services/api/Dockerfile) for all three.  Secrets: Secret Manager.  Files: gs://$GCP_PROJECT-skycheck
Cloud SQL Postgres skycheck-pg: optional (--with-sql); without it the app uses SQLite.
```

| File | Purpose |
|---|---|
| `infra/bootstrap.sh` | One-time: APIs, bucket, secrets, service accounts + IAM, optional Cloud SQL and CI service account |
| `infra/deploy.sh` | Build image, deploy api / worker / recorder job, Scheduler jobs, web to Firebase Hosting |
| `infra/teardown.sh` | Delete everything (asks you to type the project id) |
| `infra/cloudbuild-image.yaml` | Image-only Cloud Build config used by `deploy.sh` |
| `/cloudbuild.yaml` | CI/CD pipeline for the Cloud Build trigger on `main` |
| `/firebase.json`, `/.firebaserc.example` | Hosting config; `/api/**` rewrite to `skycheck-api` in `us-east1` |

## 1. Prerequisites

- A Google Cloud project **with billing enabled** (Cloud Run, Cloud SQL, Cloud Build need it). Its id goes in `GCP_PROJECT`.
- Tools: `gcloud` (tested with SDK 594), `firebase` (firebase-tools 15), `pnpm`, `docker` (only for local image tests), `openssl`.
- Your account needs Owner (or equivalent) on the project for the first bootstrap.
- Note: `--allow-unauthenticated` fails if an organization policy blocks `allUsers` (Domain Restricted Sharing).

```bash
export PATH=/opt/homebrew/share/google-cloud-sdk/bin:$PATH   # macOS Homebrew SDK
export GCP_PROJECT=skycheck-i4-4311                           # example; use your own project id
export GCP_REGION=us-east1                                   # default; firebase.json is hard-coded to it
```

### Link billing and set a budget alert (human, once, before bootstrap)

Cloud Run, Cloud SQL and Cloud Build need billing. Find your billing account id, link the project, then
create a USD 20 budget with alerts at 50/90/100% (flags checked with `--help` on SDK 594; not run yet).
A budget only **alerts by email**; it does not stop spending. Check the console now and then.

```bash
gcloud billing accounts list                                   # note ACCOUNT_ID (0X0X0X-0X0X0X-0X0X0X)
export BILLING_ACCOUNT=<ACCOUNT_ID>
gcloud billing projects link "$GCP_PROJECT" --billing-account="$BILLING_ACCOUNT"
gcloud billing budgets create --billing-account="$BILLING_ACCOUNT" \
  --display-name="skycheck-hackathon" --budget-amount=20USD \
  --filter-projects="projects/$GCP_PROJECT" \
  --threshold-rule=percent=0.5 --threshold-rule=percent=0.9 --threshold-rule=percent=1.0
```

### Log in (human, interactive; agents must not do this)

```bash
gcloud auth login
gcloud auth application-default login
gcloud config set project "$GCP_PROJECT"
firebase login
firebase projects:addfirebase "$GCP_PROJECT"     # link Firebase to the existing GCP project (once)
cp .firebaserc.example .firebaserc               # then put the project id in it (optional; scripts pass --project)
```

If `projects:addfirebase` complains that the Firebase Management API is disabled, enable
`firebase.googleapis.com` first (`gcloud services enable firebase.googleapis.com`).

## 2. One-time bootstrap

Review the plan, then run it.

```bash
./infra/bootstrap.sh --dry-run                        # prints every command
GEMINI_API_KEY=... OPENSKY_CLIENT_ID=... OPENSKY_CLIENT_SECRET=... ./infra/bootstrap.sh
# or type the values at hidden prompts:
./infra/bootstrap.sh --prompt-secrets
```

Flags: `--with-sql` (Cloud SQL, costs money, see below), `--with-ci` (service account `skycheck-build`
for the Cloud Build trigger), `--prompt-secrets`.

It creates (skipping what exists): the 9 APIs, `gs://$GCP_PROJECT-skycheck` (uniform access, public access
prevention), secrets `gemini-api-key`, `opensky-client-id`, `opensky-client-secret`, `database-url`, and service accounts:

| Service account | Roles |
|---|---|
| `skycheck-api` (public API only) | `secretmanager.secretAccessor` on `gemini-api-key` and `database-url` only (Q&A runs in the API); `storage.objectViewer` on the bucket (read-only, so a compromised API cannot rewrite replay evidence); `cloudsql.client` |
| `skycheck-worker` (worker service and recorder job) | `secretmanager.secretAccessor` on all secrets, `storage.objectUser` on the bucket, `cloudsql.client` |
| `skycheck-scheduler` | `run.invoker` on the worker service and on the recorder job only (granted by `deploy.sh`, after they exist) |
| `skycheck-build` (`--with-ci`) | `run.admin`, `artifactregistry.writer`, `logging.logWriter`, `secretmanager.viewer`, `firebasehosting.admin`, `cloudbuild.builds.builder`, `storage.objectViewer`; `iam.serviceAccountUser` on the three SAs above |

### Secrets

The api mounts only `GEMINI_API_KEY` and `DATABASE_URL`; the worker and recorder mount all four.

The Cloud SQL password is generated with `openssl rand` and never put on a command line (`gcloud sql users create`
only takes `--password=` as an argument, and `--prompt-for-password` exists only on `set-password`). `bootstrap.sh`
creates the user through the Cloud SQL Admin REST API with `curl -K -`: the bearer token and JSON body arrive on
stdin as a curl config, so neither shows in `ps`. The same value goes into `database-url` through stdin.

Secret values are never printed. They come from env vars (`GEMINI_API_KEY`, `OPENSKY_CLIENT_ID`,
`OPENSKY_CLIENT_SECRET`, `DATABASE_URL`) or hidden prompts, and are piped in on stdin
inside the script (a shell function, never a process argument; `printf '%s' "$VALUE" | gcloud secrets versions add NAME --data-file=-`). A secret that already has a version
is left alone. To rotate one by hand:

```bash
printf '%s' "$NEW_KEY" | gcloud secrets versions add gemini-api-key --data-file=- --project="$GCP_PROJECT"
./infra/deploy.sh --only services,job      # re-deploy so the new version number gets pinned
```

Services mount **pinned version numbers** (`GEMINI_API_KEY=gemini-api-key:3`). `deploy.sh` resolves the latest
version at deploy time. A secret with no version is skipped with a warning.
`adsblol-api-key` (`ADSBLOL_API_KEY`) is created too. The public API mounts only `GEMINI_API_KEY` and `DATABASE_URL`; the worker and recorder get all five. With `--with-sql`, bootstrap creates the `skycheck` SQL user and writes `database-url` in the same step (a user without a secret version gets its password reset and a new version), so the two stay in sync. Re-run `deploy.sh --only services,job` afterwards to pin the new version.

## 3. First real deploy: what a human runs and approves, in order

Nothing below has been run by an agent. Approve each step after reading its `--dry-run` output.

```bash
export GCP_PROJECT=<project-id> GCP_REGION=us-east1
gcloud auth login && gcloud config set project "$GCP_PROJECT"     # interactive
# 1. billing linked + budget alert (section 1)
# 2. creates APIs, bucket, service accounts, secrets, IAM, Cloud SQL (costs money)
./infra/bootstrap.sh --dry-run --with-sql --with-ci
GEMINI_API_KEY=... OPENSKY_CLIENT_ID=... OPENSKY_CLIENT_SECRET=... ./infra/bootstrap.sh --with-sql --with-ci
# 3. deploys 2 services (skycheck-api becomes PUBLIC), recorder job, Scheduler, Firebase
./infra/deploy.sh --dry-run --with-sql
SKYCHECK_REPLAY_DATE=<recorded day> ./infra/deploy.sh --with-sql
# 4. judging only (costs money while on): ./infra/deploy.sh --only services --with-sql --judging
```

Then run the checks under "Verify". Before step 3, run `/security-review` once.

## 3a. Deploy

```bash
./infra/deploy.sh --dry-run
./infra/deploy.sh                       # image -> api + worker -> recorder job -> Scheduler -> web
./infra/deploy.sh --judging             # api min-instances=1 (keeps it warm; costs money while on)
./infra/deploy.sh --only web            # just the front end
./infra/deploy.sh --only services,job --image REGION-docker.pkg.dev/PROJECT/skycheck/skycheck:TAG
```

Steps for `--only`: `image`, `services`, `job`, `scheduler`, `web`. The web step is skipped with a warning
until `apps/web/package.json` exists.

What gets deployed:

- `skycheck-api`: runs as `skycheck-api`, public, `SKYCHECK_ROLE=api`, 512Mi, timeout 60 s (Firebase's rewrite limit), max 5 instances.
- `skycheck-worker`: runs as `skycheck-worker`, **private**, `SKYCHECK_ROLE=worker`, 1Gi, `--timeout=300`, concurrency 1, max 1 instance (no overlapping cycles).
- Job `skycheck-recorder`: runs as `skycheck-worker`, same image, `python -m skycheck.ingest.recorder --duration 600 --traffic-interval 60 --weather-interval 300 --out gs://$GCP_PROJECT-skycheck/recordings`, task timeout 15 min, no retries.
- Scheduler `skycheck-cycle` (`*/5 * * * *`, OIDC, audience = worker URL) and `skycheck-recorder` (`*/10 * * * *`, OAuth token from `skycheck-scheduler` to `https://run.googleapis.com/v2/projects/P/locations/R/jobs/skycheck-recorder:run`).
- Firebase Hosting from `apps/web/dist`.
- Env on all three: `GCP_PROJECT`, `GCP_REGION`, `GCS_BUCKET`, `SKYCHECK_SOURCE` (default `replay`, the demo-day mode; `SKYCHECK_SOURCE=live` overrides; `SKYCHECK_REPLAY_DATE` / `SKYCHECK_REPLAY_START` are passed through when set), `LLM_PROVIDER=gemini`, `DATA_DIR=/app/data`. The wheel is installed into site-packages, so `DATA_DIR` is required; `Settings.data_dir` would otherwise point to the wrong place.

### Verify (definition of done)

```bash
WEB=https://$GCP_PROJECT.web.app
curl -s "$WEB/api/corridor" | head -c 300                       # answers through the Firebase rewrite
gcloud scheduler jobs run skycheck-cycle --location="$GCP_REGION"   # force one run now
gcloud scheduler jobs describe skycheck-cycle --location="$GCP_REGION" \
  --format='value(status.lastAttemptTime,status.code)'              # empty code / 0 = success
WORKER=$(gcloud run services describe skycheck-worker --region="$GCP_REGION" --format='value(status.url)')
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$WORKER/internal/cycle"   # must print 403
```

## 4. CI

### GitHub Actions (`.github/workflows/ci.yml`)

On PRs and pushes to `main`: job `api` (uv sync, ruff check, ruff format --check, mypy, `pytest -m "not network"`)
and job `web` (pnpm install, lint, typecheck, test, build; skipped cleanly if `apps/web/package.json` is missing).
Actions are pinned to commit SHAs. Set `"packageManager": "pnpm@x.y.z"` in `apps/web/package.json` so corepack pins pnpm.

### Cloud Build trigger on `main` (2nd-gen GitHub connection; a human does this once)

`cloudbuild.yaml` runs the API tests, builds and pushes the image, deploys api + worker (through
`infra/deploy.sh --only services`), then builds and deploys the web app. It does not touch the recorder job or Scheduler.

```bash
./infra/bootstrap.sh --with-ci                              # creates skycheck-build SA + roles
gcloud builds connections create github skycheck-gh --region="$GCP_REGION"
#  -> prints a URL: open it, authorize the Cloud Build GitHub App for the repo, then re-run
#     `gcloud builds connections describe skycheck-gh --region=$GCP_REGION` until installationState is COMPLETE
gcloud builds repositories create skycheck-repo --connection=skycheck-gh --region="$GCP_REGION" \
  --remote-uri=https://github.com/<OWNER>/<REPO>.git
gcloud builds triggers create github --name=skycheck-main --region="$GCP_REGION" \
  --repository="projects/$GCP_PROJECT/locations/$GCP_REGION/connections/skycheck-gh/repositories/skycheck-repo" \
  --branch-pattern='^main$' --build-config=cloudbuild.yaml \
  --service-account="projects/$GCP_PROJECT/serviceAccounts/skycheck-build@$GCP_PROJECT.iam.gserviceaccount.com"
```

(Flags checked with `--help` on SDK 594; the full flow has not been run.) After Cloud SQL exists, set the
trigger substitution `_WITH_SQL=--with-sql`. UNVERIFIED: whether firebase-tools authenticates from the build
service account through Application Default Credentials. If the `deploy-web` step fails on auth, run
`firebase login:ci` or deploy the web step from a laptop (`./infra/deploy.sh --only web`).

## 5. Rollback

Cloud Run keeps every revision. Send traffic back to a previous one (instant, no rebuild):

```bash
gcloud run revisions list --service=skycheck-api --region="$GCP_REGION"
gcloud run services update-traffic skycheck-api    --region="$GCP_REGION" --to-revisions=REVISION=100
gcloud run services update-traffic skycheck-worker --region="$GCP_REGION" --to-revisions=REVISION=100
```

Use `--to-latest` to go back to following the newest revision. Hosting has no rollback command in firebase-tools 15; use the
console (Hosting > Release history > Rollback) or `firebase hosting:clone SITE:VERSION_ID SITE:live --project "$GCP_PROJECT"`. Scheduler: `gcloud scheduler jobs pause skycheck-cycle --location="$GCP_REGION"`
stops cycles without deleting anything.

## 6. Costs (check the pricing pages; numbers are UNVERIFIED estimates)

| Item | Expectation |
|---|---|
| Cloud Run api/worker | Request-based billing, scale to zero, free tier covers prototype traffic. The worker runs about 12 requests/hour for up to 300 s each. `--judging` (`min-instances=1`) bills idle instance time; turn it off after judging |
| Recorder job | Runs 10 min of every 10 min, so effectively always on at 512Mi (a few USD/day at most; UNVERIFIED). **Pause it (`gcloud scheduler jobs pause skycheck-recorder ...`) when not needed** |
| Cloud SQL `db-f1-micro` (`--with-sql`) | Bills while it exists, even idle (about USD 8-10/month, UNVERIFIED). Without it the app uses SQLite |
| Cloud Scheduler | A few jobs; the free allowance covers them (UNVERIFIED) |
| Cloud Build | Free build minutes cover occasional builds (UNVERIFIED) |
| Artifact Registry / GCS / Secret Manager | Cents at this scale; recordings grow over time |
| Firebase Hosting | Free Spark-tier limits cover this |

## 7. Teardown (after the hackathon)

```bash
./infra/teardown.sh --dry-run
./infra/teardown.sh --keep-bucket      # asks you to type the project id; keeps the recordings
./infra/teardown.sh                    # also deletes the bucket
```

It deletes Scheduler jobs, Cloud Run services and job, the Artifact Registry repo, Cloud SQL, secrets, the bucket,
the service accounts and disables Firebase Hosting. It does not delete the project (`gcloud projects delete "$GCP_PROJECT"` does)
nor the Cloud Build trigger and GitHub connection (commands are printed at the end).

## Notes for other lanes

- The image is built from the **repo root** (`-f services/api/Dockerfile`) and copies `services/api/skycheck`, `data/corridor` and `data/fixtures`. Those two data directories must exist or the build fails.
- Ignore rules live in `services/api/Dockerfile.dockerignore` (the one BuildKit uses with a root context) and `services/api/.dockerignore` (kept identical).
- The recorder CLI (`python -m skycheck.ingest.recorder`) is owned by the data lane; the job fails until it exists.
- `DATABASE_URL` format with `--with-sql` is an assumption (`postgresql+pg8000://skycheck:PW@/skycheck` plus the connector using `CLOUDSQL_INSTANCE`). Confirm with the store lane.
