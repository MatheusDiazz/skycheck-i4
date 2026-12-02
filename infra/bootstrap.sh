#!/usr/bin/env bash
# One-time (re-runnable) bootstrap of SkyCheck's Google Cloud project:
# APIs, bucket, secrets, service accounts + IAM, optional Cloud SQL, optional CI service account.
#
#   GCP_PROJECT=my-proj ./infra/bootstrap.sh --dry-run        # print the plan only
#   GCP_PROJECT=my-proj ./infra/bootstrap.sh [--with-sql] [--with-ci] [--prompt-secrets]
#
# Secret values come from env vars GEMINI_API_KEY, OPENSKY_CLIENT_ID, OPENSKY_CLIENT_SECRET,
# DATABASE_URL (or are typed at a hidden prompt with --prompt-secrets). They are never printed.
# A secret that already has a version is left alone.
#
# A human must approve the first real run (it creates resources; Cloud SQL costs money).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WITH_SQL=0
WITH_CI=0
PROMPT=0

usage() { sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --with-sql) WITH_SQL=1 ;;
    --with-ci) WITH_CI=1 ;;
    --prompt-secrets) PROMPT=1 ;;
    -h | --help) usage; exit 0 ;;
    *) echo "unknown flag: $arg" >&2; usage; exit 2 ;;
  esac
done

# shellcheck source=infra/lib.sh
source "$HERE/lib.sh"
[[ "$DRY_RUN" == "1" ]] || require_gcloud

say "== SkyCheck bootstrap: project=$GCP_PROJECT region=$GCP_REGION dry_run=$DRY_RUN with_sql=$WITH_SQL with_ci=$WITH_CI"

# ---------------------------------------------------------------- APIs
say "-- enabling APIs (idempotent)"
APIS=(
  run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com
  secretmanager.googleapis.com sqladmin.googleapis.com cloudscheduler.googleapis.com
  storage.googleapis.com firebasehosting.googleapis.com iam.googleapis.com
)
run gcloud services enable "${APIS[@]}" --project="$GCP_PROJECT"

# ---------------------------------------------------------------- bucket
say "-- bucket gs://$BUCKET"
if exists gcloud storage buckets describe "gs://$BUCKET" --project="$GCP_PROJECT"; then
  say "bucket exists, skipping"
else
  run gcloud storage buckets create "gs://$BUCKET" --project="$GCP_PROJECT" \
    --location="$GCP_REGION" --uniform-bucket-level-access --public-access-prevention
fi

# ---------------------------------------------------------------- service accounts
say "-- service accounts"
for sa in "$API_SA_NAME:SkyCheck public API (read-only)" "$WORKER_SA_NAME:SkyCheck worker and recorder" \
  "$SCHEDULER_SA_NAME:SkyCheck Cloud Scheduler caller"; do
  name="${sa%%:*}"
  display="${sa#*:}"
  if exists gcloud iam service-accounts describe "${name}@${GCP_PROJECT}.iam.gserviceaccount.com" \
    --project="$GCP_PROJECT"; then
    say "service account $name exists, skipping"
  else
    run gcloud iam service-accounts create "$name" --display-name="$display" --project="$GCP_PROJECT"
  fi
done

# New service accounts can take a few seconds to be visible to IAM bindings.
[[ "$DRY_RUN" == "1" ]] || sleep 10

# ---------------------------------------------------------------- secrets
say "-- secrets (values never printed)"
for pair in "${SECRETS[@]}"; do
  secret="${pair%%:*}"
  envname="${pair#*:}"
  if exists gcloud secrets describe "$secret" --project="$GCP_PROJECT"; then
    say "secret $secret exists"
  else
    run gcloud secrets create "$secret" --replication-policy=automatic --project="$GCP_PROJECT"
  fi
  if [[ -n "$(secret_latest_version "$secret")" && "$DRY_RUN" != "1" ]]; then
    say "secret $secret already has a version, not adding another"
    continue
  fi
  value="${!envname:-}"
  if [[ -z "$value" && "$PROMPT" == "1" && "$DRY_RUN" != "1" ]]; then
    read -rsp "Value for $envname (hidden, empty to skip): " value || true
    echo
  fi
  if [[ -z "$value" && "$DRY_RUN" != "1" ]]; then
    warn "no value for $envname; $secret has no version yet (deploy.sh will skip it). Re-run with \$$envname set or --prompt-secrets."
    continue
  fi
  add_secret_version "$secret" "$value"
done

# ---------------------------------------------------------------- IAM (least privilege)
say "-- IAM for $WORKER_SA (worker service + recorder job: all secrets, bucket read/write)"
for pair in "${SECRETS[@]}"; do
  run gcloud secrets add-iam-policy-binding "${pair%%:*}" --project="$GCP_PROJECT" \
    --member="serviceAccount:$WORKER_SA" --role=roles/secretmanager.secretAccessor --quiet
done
run gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
  --member="serviceAccount:$WORKER_SA" --role=roles/storage.objectUser
run gcloud projects add-iam-policy-binding "$GCP_PROJECT" \
  --member="serviceAccount:$WORKER_SA" --role=roles/cloudsql.client --condition=None --quiet

say "-- IAM for $API_SA (public API: bucket READ-ONLY, only ${API_SECRET_IDS[*]})"
for secret in "${API_SECRET_IDS[@]}"; do
  run gcloud secrets add-iam-policy-binding "$secret" --project="$GCP_PROJECT" \
    --member="serviceAccount:$API_SA" --role=roles/secretmanager.secretAccessor --quiet
done
run gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
  --member="serviceAccount:$API_SA" --role=roles/storage.objectViewer
run gcloud projects add-iam-policy-binding "$GCP_PROJECT" \
  --member="serviceAccount:$API_SA" --role=roles/cloudsql.client --condition=None --quiet
say "(roles/run.invoker for $SCHEDULER_SA is granted by deploy.sh, after the worker and recorder exist)"

# ---------------------------------------------------------------- Cloud SQL (optional, costs money)
if [[ "$WITH_SQL" == "1" ]]; then
  say "-- Cloud SQL Postgres $SQL_INSTANCE"
  say "COST NOTE (UNVERIFIED, check the pricing page): db-f1-micro is shared-core and bills ~USD 8-10/month"
  say "while it exists, even when idle, plus storage. Delete it with infra/teardown.sh when done."
  if exists gcloud sql instances describe "$SQL_INSTANCE" --project="$GCP_PROJECT"; then
    say "instance exists, skipping create"
  else
    run gcloud sql instances create "$SQL_INSTANCE" --project="$GCP_PROJECT" \
      --database-version=POSTGRES_16 --edition=enterprise --tier=db-f1-micro \
      --region="$GCP_REGION" --availability-type=zonal --storage-size=10GB --no-backup
  fi
  if exists gcloud sql databases describe skycheck --instance="$SQL_INSTANCE" --project="$GCP_PROJECT"; then
    say "database skycheck exists"
  else
    run gcloud sql databases create skycheck --instance="$SQL_INSTANCE" --project="$GCP_PROJECT"
  fi
  # Create the Postgres user through the Cloud SQL Admin REST API. `gcloud sql users create` only
  # accepts --password on the command line (visible in ps and shell history; --prompt-for-password
  # exists only on `set-password`, not `create`). Here the bearer token and JSON body go to curl
  # as a config file on stdin (`-K -`), so neither appears in any process argv.
  sql_user_call() { # method path-suffix name password : create (POST) or reset password (PUT)
    printf '+ curl -K - %s sqladmin v1 projects/%s/instances/%s/users  (token + password via stdin, not shown)\n' \
      "$1" "$GCP_PROJECT" "$SQL_INSTANCE"
    if [[ "$DRY_RUN" == "1" ]]; then return 0; fi
    local token
    token="$(gcloud auth print-access-token)"
    printf 'header = "Authorization: Bearer %s"\nheader = "Content-Type: application/json"\ndata = "{\\"name\\":\\"%s\\",\\"password\\":\\"%s\\"}"\n' \
      "$token" "$3" "$4" |
      curl --fail-with-body -sS -X "$1" -K - \
        "https://sqladmin.googleapis.com/v1/projects/${GCP_PROJECT}/instances/${SQL_INSTANCE}/users${2}" >/dev/null
  }
  create_sql_user() { sql_user_call POST "" "$1" "$2"; }
  reset_sql_user() { sql_user_call PUT "?name=$1" "$1" "$2"; }
  sql_user_exists() {
    [[ -n "$(gcloud sql users list --instance="$SQL_INSTANCE" --project="$GCP_PROJECT" \
      --filter='name=skycheck' --format='value(name)' 2>/dev/null)" ]]
  }
  # Keep the SQL user and the database-url secret in sync: whenever the password changes, a new
  # secret version is written in the same step. Deploys pin the latest version.
  if [[ "$DRY_RUN" != "1" ]] && sql_user_exists; then
    if [[ -n "$(secret_latest_version database-url)" ]]; then
      say "sql user skycheck exists and database-url has a version: in sync, nothing to do"
    else
      say "sql user skycheck exists but database-url has no version: resetting the password"
      DB_PASSWORD="$(openssl rand -hex 16)"
      reset_sql_user skycheck "$DB_PASSWORD"
      add_secret_version database-url "postgresql+pg8000://skycheck:${DB_PASSWORD}@/skycheck"
    fi
  else
    DB_PASSWORD="$(openssl rand -hex 16)"
    create_sql_user skycheck "$DB_PASSWORD"
    # Assumption (confirm with the store lane): SQLAlchemy URL used with cloud-sql-python-connector.
    add_secret_version database-url "postgresql+pg8000://skycheck:${DB_PASSWORD}@/skycheck"
  fi
else
  say "-- Cloud SQL skipped (pass --with-sql to create $SQL_INSTANCE; the app falls back to SQLite)"
fi

# ---------------------------------------------------------------- CI service account (optional)
if [[ "$WITH_CI" == "1" ]]; then
  say "-- CI service account $BUILD_SA (used by the Cloud Build trigger)"
  if exists gcloud iam service-accounts describe "$BUILD_SA" --project="$GCP_PROJECT"; then
    say "service account $BUILD_SA_NAME exists, skipping"
  else
    run gcloud iam service-accounts create "$BUILD_SA_NAME" --display-name="SkyCheck Cloud Build" \
      --project="$GCP_PROJECT"
  fi
  for role in roles/run.admin roles/artifactregistry.writer roles/logging.logWriter \
    roles/secretmanager.viewer roles/firebasehosting.admin roles/cloudbuild.builds.builder \
    roles/storage.objectViewer; do
    run gcloud projects add-iam-policy-binding "$GCP_PROJECT" \
      --member="serviceAccount:$BUILD_SA" --role="$role" --condition=None --quiet
  done
  for target in "$API_SA" "$WORKER_SA" "$SCHEDULER_SA"; do
    run gcloud iam service-accounts add-iam-policy-binding "$target" --project="$GCP_PROJECT" \
      --member="serviceAccount:$BUILD_SA" --role=roles/iam.serviceAccountUser --quiet
  done
fi

say "== bootstrap done. Next: infra/deploy.sh"
