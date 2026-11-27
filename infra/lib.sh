#!/usr/bin/env bash
# Shared helpers for infra/*.sh. Source it; do not run it.
# shellcheck shell=bash disable=SC2034

DRY_RUN="${DRY_RUN:-0}"

: "${GCP_PROJECT:?Set GCP_PROJECT (the Google Cloud project id)}"
GCP_REGION="${GCP_REGION:-us-east1}"

# Resource names (single source of truth for all scripts).
BUCKET="${GCP_PROJECT}-skycheck"
AR_REPO="skycheck"
API_SVC="skycheck-api"
WORKER_SVC="skycheck-worker"
RECORDER_JOB="skycheck-recorder"
SQL_INSTANCE="skycheck-pg"
API_SA_NAME="skycheck-api"        # public API: read-only bucket, only the secrets the API needs
WORKER_SA_NAME="skycheck-worker"  # worker service + recorder job: bucket write, all secrets
SCHEDULER_SA_NAME="skycheck-scheduler"
BUILD_SA_NAME="skycheck-build"
API_SA="${API_SA_NAME}@${GCP_PROJECT}.iam.gserviceaccount.com"
WORKER_SA="${WORKER_SA_NAME}@${GCP_PROJECT}.iam.gserviceaccount.com"
SCHEDULER_SA="${SCHEDULER_SA_NAME}@${GCP_PROJECT}.iam.gserviceaccount.com"
BUILD_SA="${BUILD_SA_NAME}@${GCP_PROJECT}.iam.gserviceaccount.com"
# secret id -> env var name inside the container
SECRETS=(
  "gemini-api-key:GEMINI_API_KEY"
  "opensky-client-id:OPENSKY_CLIENT_ID"
  "opensky-client-secret:OPENSKY_CLIENT_SECRET"
  "database-url:DATABASE_URL"
)

# Secrets the PUBLIC api may read (Q&A runs in the API, so it needs the Gemini key).
API_SECRET_IDS=(gemini-api-key database-url)

# Echo "yes" if secret id $1 is readable by the API service account.
api_may_read() {
  local s
  for s in "${API_SECRET_IDS[@]}"; do [[ "$s" == "$1" ]] && return 0; done
  return 1
}

say() { printf '%s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# Print a command, then run it unless --dry-run.
run() {
  printf '+ %s\n' "$(printf '%q ' "$@")"
  if [[ "$DRY_RUN" == "1" ]]; then return 0; fi
  "$@"
}

# Add a secret version from a value held in a shell variable. The value travels only through a
# pipe inside this shell (printf is a builtin), never through any process argv.
# usage: add_secret_version SECRET_ID VALUE
add_secret_version() {
  printf '+ printf %%s <value> | gcloud secrets versions add %s --data-file=- --project=%s\n' "$1" "$GCP_PROJECT"
  if [[ "$DRY_RUN" == "1" ]]; then return 0; fi
  printf '%s' "$2" | gcloud secrets versions add "$1" --data-file=- --project="$GCP_PROJECT"
}

# Like run, but prints DISPLAY instead of the real argv (for commands whose args hold a secret).
run_masked() {
  local display="$1"
  shift
  printf '+ %s\n' "$display"
  if [[ "$DRY_RUN" == "1" ]]; then return 0; fi
  "$@"
}

# Run a read-only check quietly. In --dry-run nothing is queried: report "does not exist"
# so the plan shows every create step. Returns the command's exit status.
exists() {
  if [[ "$DRY_RUN" == "1" ]]; then return 1; fi
  "$@" >/dev/null 2>&1
}

# Latest enabled version number of a secret (empty if none). Read-only.
secret_latest_version() {
  if [[ "$DRY_RUN" == "1" ]]; then
    # DRY_RUN_MISSING_SECRETS="id1,id2" simulates secrets without a version (tests).
    [[ ",${DRY_RUN_MISSING_SECRETS:-}," == *",$1,"* ]] || printf '1'
    return 0
  fi
  local name
  name="$(gcloud secrets versions describe latest --secret="$1" --project="$GCP_PROJECT" \
    --format='value(name)' 2>/dev/null || true)"
  printf '%s' "${name##*/}"
}

require_gcloud() {
  command -v gcloud >/dev/null 2>&1 || die "gcloud not found (add /opt/homebrew/share/google-cloud-sdk/bin to PATH)"
}

parse_common_flag() {
  # usage: parse_common_flag "$arg" ; returns 0 if consumed
  case "$1" in
    --dry-run) DRY_RUN=1; return 0 ;;
  esac
  return 1
}
