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
for sa in "$RUNTIME_SA_NAME:SkyCheck Cloud Run runtime" "$SCHEDULER_SA_NAME:SkyCheck Cloud Scheduler caller"; do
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
  # shellcheck disable=SC2016
  run_masked "printf '%s' \"\$$envname\" | gcloud secrets versions add $secret --data-file=- --project=$GCP_PROJECT" \
    bash -c 'printf "%s" "$1" | gcloud secrets versions add "$2" --data-file=- --project="$3"' _ "$value" "$secret" "$GCP_PROJECT"
done

# ---------------------------------------------------------------- IAM (least privilege)
say "-- IAM for $RUNTIME_SA"
for pair in "${SECRETS[@]}"; do
  secret="${pair%%:*}"
  run gcloud secrets add-iam-policy-binding "$secret" --project="$GCP_PROJECT" \
    --member="serviceAccount:$RUNTIME_SA" --role=roles/secretmanager.secretAccessor --quiet
done
run gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
  --member="serviceAccount:$RUNTIME_SA" --role=roles/storage.objectUser
run gcloud projects add-iam-policy-binding "$GCP_PROJECT" \
  --member="serviceAccount:$RUNTIME_SA" --role=roles/cloudsql.client --condition=None --quiet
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
  sql_user_exists() {
    [[ -n "$(gcloud sql users list --instance="$SQL_INSTANCE" --project="$GCP_PROJECT" \
      --filter='name=skycheck' --format='value(name)' 2>/dev/null)" ]]
  }
  if [[ "$DRY_RUN" != "1" ]] && sql_user_exists; then
    say "sql user skycheck exists"
  else
    DB_PASSWORD="$(openssl rand -hex 16)"
    run_masked "gcloud sql users create skycheck --instance=$SQL_INSTANCE --password=<random, not shown> --project=$GCP_PROJECT" \
      gcloud sql users create skycheck --instance="$SQL_INSTANCE" --password="$DB_PASSWORD" --project="$GCP_PROJECT"
    if [[ "$DRY_RUN" == "1" || -z "$(secret_latest_version database-url)" ]]; then
      # Assumption (confirm with the store lane): SQLAlchemy URL used with cloud-sql-python-connector.
      DB_URL="postgresql+pg8000://skycheck:${DB_PASSWORD}@/skycheck"
      # shellcheck disable=SC2016
      run_masked "printf '%s' <database url> | gcloud secrets versions add database-url --data-file=- --project=$GCP_PROJECT" \
        bash -c 'printf "%s" "$1" | gcloud secrets versions add database-url --data-file=- --project="$2"' _ "$DB_URL" "$GCP_PROJECT"
    fi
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
  for target in "$RUNTIME_SA" "$SCHEDULER_SA"; do
    run gcloud iam service-accounts add-iam-policy-binding "$target" --project="$GCP_PROJECT" \
      --member="serviceAccount:$BUILD_SA" --role=roles/iam.serviceAccountUser --quiet
  done
fi

say "== bootstrap done. Next: infra/deploy.sh"
